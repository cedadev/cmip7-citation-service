import copy
import hashlib
import json
import logging
import re
from typing import Union
from datetime import datetime

import requests
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from rest_framework import serializers
from rest_framework.exceptions import MethodNotAllowed

from citations.consumer.write import create_instance, update_instance
from citations.external import publish_record
from citations.facet_mappings import (
    BACKUP_REPOS,
    ESGVOC_FACET_LABELS,
    ESGVOC_TITLE_LABELS,
    FACET_ABSTRACT_DESCRIPTIONS,
)
from citations.models import (
    Citations,
    CitationParty,
    FundingStreams,
    Institutions,
    Parties,
    References,
    FailedRequests,
    extract_from_orcid,
    locate_institute,
    publisher_paused
)
from citations.utils import logstream, add_new_references, party_hash_func
from citations.validators import validate_component, validate_project

try:
    import esgvoc.api as ev
except ImportError:
    ev = None

logger = logging.getLogger(__name__)
logger.addHandler(logstream)
logger.propagate = False


def mint_doi_for_data(data: dict, id: str) -> dict | None:
    """
    'Data' is the partially serialized content for the record to be published.

    - Expand all creators (proper serialization)
    - Expand all funders
    - Expand all references
    - Send data to publish record

    This function is considered a 'core' function because it relies on access
    to the models of this application.
    """
    data = copy.deepcopy(data)

    if data['primary_id'] == settings.SUPPORT_ID:
        # Not allowed
        raise ValidationError('Unable to mint DOI for record with "Citation Support" as primary author.')

    creators = [
        PartiesSerializer(instance=Parties.objects.get(pk=data["primary_id"])).get_data()
    ] + [
        PartiesSerializer(instance=Parties.objects.get(pk=pk)).get_data()
        for pk in data["contacts"]
    ]

    data["creators"] = creators

    funders = [
        FundingStreamsSerializer(instance=FundingStreams.objects.get(pk=pk)).get_data()
        for pk in data["funders"]
    ]

    data["funders"] = funders

    for reltype in ["cites", "is_cited_by", "is_referenced_by"]:
        data[reltype] = [
            ReferencesSerializer(instance=References.objects.get(pk=pk)).get_data()
            for pk in data.get(reltype, [])
        ]

    status, pubdata = publish_record(data, id=id)
    if status:
        return pubdata


def institution_mappings(institution_id: str, project_id: str = "cmip7") -> str:
    """
    Apply known institution mappings given the institution_id which is most likely the acronym.
    """

    if not ev:
        # No ESGVOC - use either mapping or return basic info.
        try:
            mappings = requests.get(settings.INSTITUTION_MAPPINGS_URL).json()
            return mappings[institution_id.lower()]
        except Exception:
            return {"name": institution_id, "acronym": institution_id}

    esgvoc_institution = {v: k for k, v in ESGVOC_FACET_LABELS.get(project_id, {}).items()}.get(
        "institution_id"
    )

    if not esgvoc_institution:
        logger.info("Institution not defined or project ID not known")
        return {}

    # Get the institution from esgvoc
    component = ev.get_term_in_collection(
        project_id=project_id, 
        collection_id=esgvoc_institution, 
        term_id=institution_id.lower().replace('_','-') # Shift to dashes
    ) or ev.get_term_in_collection(
        project_id=project_id,
        collection_id=esgvoc_institution,
        term_id=institution_id.lower().replace('-','_') # Shift to underscores
    )

    data = {"name": institution_id, "acronym": institution_id}
    if component:

        name = getattr(component, "description", institution_id)
        if len(name) > 120:
            name = institution_id

        data.update(
            {
                "name": name,
                "acronym": getattr(component, "acronyms", [institution_id])[0],
            }
        )

        country = None
        try:
            if len(component.members) == 1:
                country = component.members[0].location[0].country
        except Exception as e:
            pass

        if country:
            data.update({"country": country})
    return data


def title_from_facets(
    data: dict, raise_exceptions: bool = True
) -> tuple: # valid, title, response
    """
    Validate by generating the expected title from the facets.

    Facet title generation is `project_id` specific. If the `project_id` is not contained
    in the data, this function should not be run, but will return a None value."""

    if not bool(data.get("project_id")):
        v = ValidationError('Missing "project_id"')
        if raise_exceptions:
            raise v
        return False, '', v

    missing = []

    project_id = data["project_id"].lower()

    try:
        validate_project(project_id)
    except Exception as e:
        if raise_exceptions:
            raise e
        return False, '', e

    invalids = []

    for label, facet in ESGVOC_FACET_LABELS[project_id].items():

        if not data.get(facet, False):
            missing.append(facet)
            continue

        if facet == 'project_id':
            # No longer validating project_id - this is validated separately 
            # as the project ID with every query, as well as above.
            continue

        status, component, _ = validate_component(
            data.get(facet).lower(),
            label,
            project_id=project_id,
            raise_exception=raise_exceptions,
            repo=BACKUP_REPOS.get(project_id),
        )
        if not status:
            invalids.append(f'{label}={component}')

    pseudo_title = ".".join([data.get(facet,'<MISSING>') for facet in ESGVOC_TITLE_LABELS.get(project_id)])

    if invalids:
        v = ValidationError(f'The following combinations are not valid: {", ".join(invalids)}')
        if raise_exceptions:
            raise v
        return False, pseudo_title, v

    if len(missing) > 0:
        v = ValidationError(f'Missing components: {missing}')
        if raise_exceptions:
            raise v
        return False, pseudo_title, v

    if project_id == "cmip7":

        status, component, response = validate_component(
            data.get("activity_id"),
            "activity",
            project_id=project_id,
            requested="experiments",
        )
        if not status:
            if raise_exceptions:
                raise response
            return False, pseudo_title, response

        experiments = (
            component
            or []
        )
        if data.get("experiment_id").lower() not in experiments:
            v = ValidationError(
                f"{data.get('experiment_id')} not valid for {data.get('activity_id')}: Valid experiments are {experiments}"
            )
            if raise_exceptions:
                raise v
            return False, pseudo_title, v

    return True, pseudo_title, None


def assemble_license_info(data: dict) -> str:
    """
    Determine the paragraph of text to use for the license.
    """
    project_id = data.get("project_id").lower()

    license = []
    if hasattr(settings, "LICENSE_TEXT"):
        print(project_id.lower(), settings.LICENSE_TEXT.keys())
        if project_id in settings.LICENSE_TEXT:
            license += settings.LICENSE_TEXT[project_id.lower()].replace(
                'INSTITUTION_ID',
                data['institution_id']
            ).split('.')

    license = [lp for lp in license if lp.replace("\n", "")]

    return ".".join(license).replace("\n", "") + '.'


# def authors_from_esgvoc(data: dict):
#     """
#     Extract any authors from ev
#     """
#     if not ev:
#         return ""

#     # Extract existing contact authors

#     new_contacts = {}
#     existing_ids = []

#     project_id = data.get("project_id").lower()
    
#     facet_labels = ESGVOC_FACET_LABELS[project_id]

#     for label in FACET_ABSTRACT_DESCRIPTIONS.keys():
#         if label not in facet_labels:
#             continue

#         facet = facet_labels[label]

#         if not bool(data.get(facet)):
#             continue
        
#         component = ev.get_term_in_collection(
#             project_id=project_id, 
#             collection_id=label, 
#             term_id=data[facet].lower().replace('_','-') # Shift to dashes
#         ) or ev.get_term_in_collection(
#             project_id=project_id, 
#             collection_id=label, 
#             term_id=data[facet].lower().replace('-','_') # Shift to underscores
#         )

#         authors = getattr(component, 'authors',None)
#         if authors:

#             for party in authors:
#                 c = {
#                     'first_name':party['name'].split(' ')[0],
#                     'last_name': party['name'].split(' ')[-1],
#                     'orcid':party.get('orcid',None),
#                     'email':party.get('email',None)
#                 }
#                 if len(party.split(' ')) > 2:
#                     c['middle_names'] = party['name'].split(' ')[1:-1]

#                 party_id = party_hash_func(c)
#                 if party_id not in new_contacts and party_id not in existing_ids:
#                     new_contacts[party_id] = c

#     # Return all contacts that are new

#     return [c for c in new_contacts.values()]

def abstract_from_esgvoc(data: dict):
    """
    Determine the paragraph of abstract text from esgvoc parameters.
    """

    # No auto-abstract if no ESGVOC integration.
    if not ev:
        return ""

    project_id = data.get("project_id").lower()

    facet_labels = ESGVOC_FACET_LABELS[project_id]

    abstract = []
    for label, facet_desc in FACET_ABSTRACT_DESCRIPTIONS.items():
        if label not in facet_labels:
            continue

        facet = facet_labels[label]
        if not bool(data.get(facet)):
            continue

        entry = []
        component = ev.get_term_in_collection(
            project_id=project_id, 
            collection_id=label, 
            term_id=data[facet].lower().replace('_','-') # Shift to dashes
        ) or ev.get_term_in_collection(
            project_id=project_id, 
            collection_id=label, 
            term_id=data[facet].lower().replace('-','_') # Shift to underscores
        )

        description = getattr(component, "description", data[facet])
        if not bool(description):
            description = f'{facet}: {data[facet]}'

        entry.append(description)

        if getattr(component, "labels", None):
            entry.append(",".join(component.labels))

        if isinstance(facet_desc, list):
            # Rendering institution description
            descs = facet_desc
            abstract.append(
                descs[0]
                + " - ".join(entry)
                + descs[1]
                + data["source_id"]
                + descs[2]
                + data["experiment_id"]
                + descs[3]
            )
        else:
            abstract.append(facet_desc + " - ".join(entry))

    if abstract and hasattr(settings, "GENERAL_INFO"):
        if project_id in settings.GENERAL_INFO:
            abstract += [settings.GENERAL_INFO[project_id]]

    if abstract and hasattr(settings, "CEDA_INFO"):
        abstract += [settings.CEDA_INFO]

    return "\n\n".join([a.replace("\n", "") for a in abstract])


def chain_new_objects(
    data: dict,
    serializer: serializers.ModelSerializer,
    model: type[models.Model],
    optionals: list = None,
    allow_update: bool = False,
    user_id: str | None = None
) -> str:
    """
    Create new model instances if required, or return the ID of the existing instance.

    This includes locating the existing record based on some filter kwargs (normally just the ID)
    to identify the existing instance.
    """

    optionals = optionals or []
    filters = {'pk': serializer.Meta.get_id(data)}
    for opt in optionals:
        if data.get(opt):
            filters[opt] = data[opt]
    instance = model.objects.filter(**filters)

    # Create instance if not specified.
    if not instance:
        serial = serializer(data=data | {'user_id':user_id})
        serial.is_valid(raise_exception=True)
        serial.save()
        inst_pk = serial.instance["id"]
    else:
        # Ensure no resetting of ID for existing record
        data.pop('id',None)
        data.pop('pk',None)
        # Update the existing record with new data - if allowed
        instance = instance[0]
        serial = serializer(data=data | {'user_id':user_id}, instance=instance)

        serial.is_valid(raise_exception=True)
        update = False

        # Some record types cannot be updated using this mechanism.
        if allow_update:
            for k, v in data.items():
                if v != getattr(instance, k):
                    update = True

        # Save the record only if an update is required - will cut down on
        # extra kafka messages if that is in place.
        if update:
            serial.save()
        inst_pk = instance.pk

    # Returns the id of the record
    # NOTE: If the internal kafka queue is set up, it is possible the ID will be for a record that does not yet exist.
    return inst_pk


class GenericSerializerMixin(serializers.ModelSerializer):

    def get_data(self):
        return self.data

    def to_internal_value(self, data):

        data = data.copy()
        if self.context.get("view"):
            if "pk" in self.context["view"].kwargs:
                data["id"] = self.context["view"].kwargs["pk"]

        return data

    def filter_data(self, validated_data: dict, user_id: str) -> dict:
        """
        Filter out unrecognised parameters.

        Also runs the `fill_data_parameters` method to auto-generate content.
        """
        filtered_data = {}
        validated_data = self.fill_data_parameters(validated_data, user_id=user_id)
        for k in list(validated_data.keys()):

            # Check value
            if str(validated_data[k]).startswith(' ') or str(validated_data[k]).endswith(' '):
                raise MethodNotAllowed(f'The field "{k}" cannot start or end with a "space"')

            # Check key
            if (
                k in self.Meta.fields
                or k.replace("_id", "") in self.Meta.id_relations
                or k in self.Meta.internal_fields
            ):
                filtered_data[k] = validated_data.get(k, None)

        return filtered_data

    def replace_id_relations(self, validated_data: dict) -> dict:
        """
        Replace relations like `primary` in the citations model with `primary_id`
        """

        for k in getattr(self.Meta, "id_relations", []):
            if k in validated_data:
                validated_data[k + "_id"] = validated_data.pop(k)
        return validated_data

    def create(self, validated_data):
        """
        Create and return a model instance given validated data.
        """

        publish: bool = validated_data.pop("publish", False)
        user_id: str = validated_data.pop("user_id", "anon")

        filtered_data = self.filter_data(validated_data, user_id=user_id)

        # Check for required fields
        for k in self.Meta.required_fields:
            if k in getattr(self.Meta, "id_relations", []):
                if k + "_id" not in filtered_data:
                    raise MethodNotAllowed(f'Submission without "{k}" field')
                continue

            if (
                k not in filtered_data
                and getattr(self.Meta, "field_mappings", dict()).get(k)
                not in filtered_data
            ):
                raise MethodNotAllowed(f'Submission without "{k}" field')

        # Determine ID of specific record to be created
        pk = filtered_data[self.Meta.model._meta.pk.name]

        filtered_data = self.replace_id_relations(filtered_data)

        # If trying to create an existing record, switch to updating it.
        if self.Meta.model.objects.filter(pk=pk):
            return self.update(
                self.Meta.model.objects.get(pk=pk), filtered_data | {'publish': publish}
            )

        # Run publication (DOI Minting workflow)
        if publish and not publisher_paused():
            pubdata = mint_doi_for_data(filtered_data, id=pk)
            if isinstance(pubdata, dict):
                filtered_data.update(pubdata)

        # Use Kafka-enabled instance creation
        create_instance(
            self.Meta.model,
            user=user_id,
            update_handler=handle_update,
            required_fields=self.Meta.required_fields,
            **filtered_data,
        )
        return filtered_data

    def update(self, instance, validated_data: dict):
        """
        Update and return an existing instance, given the validated data.
        """

        publish: bool = validated_data.pop("publish", False)
        user_id: str = validated_data.pop("user_id", "anon")

        filtered_data = self.filter_data(validated_data, user_id=user_id)
        filtered_data = self.replace_id_relations(filtered_data)
        id = filtered_data.pop("id", None)

        if len(filtered_data.keys()) == 0:
            raise MethodNotAllowed("No updates supplied")

        # Check attempts to change id-related fields that are immutable.
        for field in getattr(self.Meta, "immutable_fields", []):
            if filtered_data.get(field) != getattr(
                instance, field
            ) and filtered_data.get(field, None):
                raise MethodNotAllowed(f'The field "{field}" is immutable')

        # Run publication (DOI Minting workflow)
        if publish and not publisher_paused():
            pubdata = mint_doi_for_data(filtered_data, id=id)
            if isinstance(pubdata, dict):
                filtered_data.update(pubdata)

        # Use Kafka-enabled instance updating
        update_instance(
            self.Meta.model,
            user=user_id,
            update_handler=handle_update,
            id=instance.id,
            **filtered_data,
        )
        return filtered_data


class InstitutionsSerializer(GenericSerializerMixin):
    class Meta:
        model = Institutions
        required_fields = ["name"]
        fields = ["name", "acronym", "country", "id"]
        relations = []
        id_relations = []
        internal_fields = []

        @classmethod
        def get_id(cls, data):
            if 'pk' in data and 'name' not in data:
                return data['pk']

            return hashlib.sha1(data["name"].encode()).hexdigest()

    def fill_data_parameters(self, data, *args, **kwargs):
        """
        Auto-fill content into the data dict.
        """

        data["id"] = InstitutionsSerializer.Meta.get_id(data)

        inst = Institutions.objects.filter(id=data['id'])
        if inst:
            return data

        if data.get('acronym',None) is None and data.get('country',None) is None:
        # Only ID provided - fill values from ROR API calls
            data.update(locate_institute(data["name"]))

        return data


class FailedRequestsSerializer(GenericSerializerMixin):
    class Meta:
        model = FailedRequests
        required_fields = ['id', 'reason']
        fields = required_fields

    def fill_data_parameters(self, data: dict, *args, **kwargs):
        return data


class PartiesSerializer(GenericSerializerMixin):
    affiliations = InstitutionsSerializer(required=False, many=True)

    class Meta:
        model = Parties
        required_fields = ["first_name", "last_name"]
        immutable_fields = ["first_name", "last_name", "middle_names"]
        fields = immutable_fields + ["email", "orcid", "affiliations", "id"]
        relations = ["affiliations"]
        internal_fields = []
        id_relations = []

        @classmethod
        def get_id(cls, data):
            if 'pk' in data and 'first_name' not in data:
                return data['pk']
            naming_hash = (
                data["first_name"]
                + data.get("middle_names", "")
                + data.get("last_name")
            )
            return hashlib.sha1(naming_hash.encode()).hexdigest()

    def fill_data_parameters(self, data: dict, user_id: str):
        """
        Auto-fill content into the data dict.
        """

        affiliation_data = []
        affils = data.pop('affiliations',[]) or []

        if isinstance(affils, str):
            affils = json.loads(affils)

        for affil in affils:
            if isinstance(affil, str):
                affil = json.loads(affil)
            affiliation_data += [affil]

        # Pull from ORCID only if no other affiliations already supplied
        if data.get("orcid", None) and len(affiliation_data) == 0:
            affiliation_data += extract_from_orcid(data["orcid"])

        # While not pulling ORCID as well as existing affiliations,
        # affiliations may be duplicated in Party submitted info.
        affil_matches = {}
        for a in affiliation_data:

            if isinstance(a,str):
                if a not in affil_matches:
                    affil_matches[a] = {}
                affil_matches[a].update({'name':a})
            else:
                if a['name'] not in affil_matches:
                    affil_matches[a['name']] = {}
                affil_matches[a['name']].update(a)

        # Create new institutions from the affiliations for this Author/Party
        if len(affil_matches.values()) > 0:
            data["affiliations"] = [
                chain_new_objects(
                    a,
                    InstitutionsSerializer,
                    Institutions,
                    user_id=user_id
                )
                for a in affil_matches.values()
            ]

        # ALWAYS reset ID of party object as it comes in.
        # Add ID from hashed version of all names
        data["id"] = PartiesSerializer.Meta.get_id(data)

        return data


class FundingStreamsSerializer(GenericSerializerMixin):
    affiliation = serializers.StringRelatedField(required=False)

    class Meta:
        model = FundingStreams
        required_fields = ["name"]
        fields = ["name", "affiliation", "id"]
        relations = []
        id_relations = ["affiliation"]
        internal_fields = []

        @classmethod
        def get_id(cls, data):
            if 'pk' in data:
                return data['pk']
            if 'id' in data:
                return data['id']
            return hashlib.sha1(data["name"].encode()).hexdigest()

    def fill_data_parameters(self, data: dict, user_id: str):
        """
        Auto-fill content into the data dict.
        """

        if "affiliation" in data:
            affiliation = data.pop("affiliation")

            data["affiliation_id"] = chain_new_objects(
                {"name": affiliation},
                InstitutionsSerializer,
                Institutions,
                user_id=user_id
            )

        if "id" not in data:
            data["id"] = FundingStreamsSerializer.Meta.get_id(data)

        return data


class ReferencesSerializer(GenericSerializerMixin):

    class Meta:
        model = References
        fields = ["title", "citeas", "id"]
        required_fields = ["id"]
        relations = []
        id_relations = []
        field_mappings = {"DOI": "id"}
        internal_fields = []

        @classmethod
        def get_id(cls, data):
            # References MUST have an ID
            return data['id']

    def fill_data_parameters(self, data: dict, *args, **kwargs):
        """
        No data filling for references
        """
        return data


class CitationsSerializer(GenericSerializerMixin):
    primary = PartiesSerializer(required=False)
    contacts = PartiesSerializer(required=False, many=True)
    institutions = InstitutionsSerializer(required=False, many=True)
    funders = FundingStreamsSerializer(required=False, many=True)
    is_cited_by = ReferencesSerializer(required=False, many=True)
    is_referenced_by = ReferencesSerializer(required=False, many=True)
    cites = ReferencesSerializer(required=False, many=True)

    class Meta:
        model = Citations
        citation_types = ["is_cited_by", "is_referenced_by", "cites"]

        # Core Facet Labels from the Database
        fields = [
            "title",
            "abstract",
            "drs_url",
            "doi_url",
            "rights",
            "license",
            "primary",
            "contacts",
            "institutions",
            "funders",
            "id",
            "version",
            "publication_timestamp",
            "project_id",
            "activity_id",
            "domain_id",
            "institution_id",
            "source_id",
            "experiment_id",
            "cites",
            "is_cited_by",
            "is_referenced_by",
        ]
        search_facets = [
            "project_id",
            "activity_id",
            "domain_id",
            "institution_id",
            "source_id",
            "experiment_id"
        ]
        required_fields = ["title", "version", "primary"]
        non_copying_fields = ["doi_url", "publication_timestamp","abstract", "experiment_id"]
        id_relations = ["primary"]
        insert_order_relations = ["contacts"]
        immutable_fields = ['title','id','version']

        relations = [
            "contacts",
            "institutions",
            "funders",
            "is_cited_by",
            "is_referenced_by",
            "cites",
        ]
        internal_fields = ["editable", "published"]

    def is_valid(self, *args, raise_exception: bool = False, **kwargs):
        super().is_valid(*args, raise_exception=raise_exception, **kwargs)

        if "project_id" not in self._validated_data:
            if raise_exception:
                raise ValidationError('Missing "project_id" for citation.')

        # Custom validation here.
        _, title, _ = title_from_facets(self._validated_data, raise_exceptions=raise_exception)

        if not bool(self._validated_data.get("title", False)):
            if not title:
                raise ValidationError(
                    "Missing the `project_id` facet and no other title provided."
                )
            elif isinstance(title, list):
                raise ValidationError(
                    f"Missing facets: {title} - unable to generate title and no title provided."
                )
            self._validated_data["title"] = title

    def get_data(self):
        data = dict(self.data)
        data['contacts'] = self.get_contacts()
        return data

    def get_contacts(self):
        contact_relations = CitationParty.objects.filter(citation=self.instance)
        return [PartiesSerializer(c.party).get_data() for c in contact_relations]

    def _set_order(self, instance, contacts):

        CitationParty.objects.filter(citation=instance).delete()

        for pos, field in enumerate(contacts):
            c = CitationParty.objects.filter(
                citation=instance,
                party=Parties.objects.get(id=field),
            )
            if c:
                c = c[0]
                c.position = pos
            else:
                c = CitationParty.objects.create(
                    citation=instance,
                    party=Parties.objects.get(id=field),
                    position=pos
                )
            c.save()

    def create(self, validated_data):
        """
        Apply extra validation to the citation record.

        This validates the ``search_facets`` if they have been provided to this record.
        """

        # Enforces valid facets for all records - but don't have to match title structure.

        filtered_data = super().create(validated_data)

        # Ensure correct ordering - parties only
        instance = Citations.objects.filter(title=filtered_data['title'], version=filtered_data['version'])[0]
        self._set_order(instance, filtered_data.get('contacts',[]))

        return filtered_data

    def update(self, instance, validated_data: dict):

        filtered_data = super().update(instance, validated_data)
        self._set_order(instance, filtered_data.get('contacts',[]))

        return filtered_data

    def fill_data_parameters(self, data: dict, user_id: str):
        """
        Update the data in a POST request.

        Locate or create references based on the provided information.
        """

        # We don't care here if any references were added new. All will be saved.

        # Format references correctly - coming from Forms they may be auto-fitted to IDs
        for reftype in self.Meta.citation_types:
            ref_jsons = []
            for ref in data.get(reftype, []):
                if isinstance(ref, str):

                    if not References.objects.filter(pk=ref):
                        raise ValueError(
                            "Unable to interpret reference ID with no existing " \
                            "reference record."
                        )

                    ref_jsons.append(
                        ReferencesSerializer(
                            References.objects.get(pk=ref)).data
                    )
            data[reftype] = ref_jsons

        data, _ = add_new_references(data, self.Meta.citation_types)

        # Auto-fill from ESGVOC
        if not bool(data.get("abstract")):
            data["abstract"] = abstract_from_esgvoc(data)
        if not bool(data.get("rights")):
            data["rights"] = settings.DEFAULT_RIGHTS  # 'CC-BY-4.0' SPDX identifier
        if not bool(data.get("license")):
            data["license"] = assemble_license_info(data)

        # Chain create institution
        if data.get("institution_id"):
            # Create new institution as below, and add to the main affiliated institutions

            inst_data = institution_mappings(data["institution_id"], data['project_id'].lower())

            institution = chain_new_objects(
                inst_data,
                InstitutionsSerializer,
                Institutions,
                allow_update=True,
                user_id=user_id
            )
            if "institutions" not in data:
                data["institutions"] = []

            data["institutions"].append(institution)

        if data.get("version") is None and data.get("id") is None:

            # Version is auto-assigned
            version = len(self.Meta.model.objects.filter(title=data["title"])) + 1
            data["version"] = version

            # Identifier is auto-assigned
            id = data["title"] + "_v" + str(data["version"])
            data["id"] = id

        optional_party = list(
            set(PartiesSerializer.Meta.immutable_fields)
            - set(PartiesSerializer.Meta.required_fields)
        )
        # Unpack primaries, contacts
        if data.get("primary"):
            primary = data.pop("primary")
            if isinstance(primary, dict):
                # This does not correctly create institution objects
                search_primary = chain_new_objects(
                    primary,
                    PartiesSerializer,
                    Parties,
                    optionals=optional_party,
                    user_id=user_id,
                    allow_update=True
                )
                primary = search_primary
            data["primary_id"] = primary

        if data.get("contacts"):
            contacts = []
            for contact in data.pop("contacts"):
                if isinstance(contact, dict):
                    search_contact = chain_new_objects(
                        contact,
                        PartiesSerializer,
                        Parties,
                        optionals=optional_party,
                        user_id=user_id,
                        allow_update=True
                    )
                    contacts.append(search_contact)
                else:
                    contacts.append(contact)
            data["contacts"] = contacts

        # Unpack funders
        if data.get("funders"):
            funders = []
            for funder in data.pop("funders"):
                if isinstance(funder, dict):
                    search_funder = chain_new_objects(
                        funder,
                        FundingStreamsSerializer,
                        FundingStreams,
                        user_id=user_id
                    )
                    funders.append(search_funder)
                else:
                    funders.append(funder)
            data["funders"] = funders

        # Unpack institutions
        if data.get("institutions"):
            institutions = []
            for institution in data.pop("institutions"):
                if isinstance(institution, dict):
                    search_institution = chain_new_objects(
                        institution,
                        InstitutionsSerializer,
                        Institutions,
                        user_id=user_id
                    )
                    institutions.append(search_institution)
                else:
                    institutions.append(institution)
            data["institutions"] = institutions

        # Unpack references - obtained via ESGVOC or UI
        for citation_type in self.Meta.citation_types:
            if not data.get(citation_type):
                continue
            references = []
            for ref in data.pop(citation_type):
                if isinstance(ref, dict):
                    reference = chain_new_objects(
                        ref,
                        ReferencesSerializer,
                        References,
                        allow_update=True,
                        user_id=user_id
                    )
                    references.append(reference)
                else:
                    references.append(ref)
            data[citation_type] = references

        data["published"] = False
        if data.get("doi_url", None):
            data["published"] = True

            # If a record contains a DOI but no publication_timestamp 
            # it was not published by the citation service, thus the 
            # publication timestamp is generated.
            
            if not bool(data.get('publication_timestamp')):
                data["publication_timestamp"] = datetime.now().strftime('%Y-%m-%dT%H:%M:%SZ')

        return data


dj_tables = {
    "citations": Citations,
    "institutions": Institutions,
    "fundingstreams": FundingStreams,
    "parties": Parties,
    "references": References,
}

dj_serializers = {
    "citations": CitationsSerializer,
    "institutions": InstitutionsSerializer,
    "fundingstreams": FundingStreamsSerializer,
    "parties": PartiesSerializer,
    "references": ReferencesSerializer,
}


def handle_update(table: str, method: str, content: dict):
    """
    Handle ANY ORM Request updates here.

    This function is passed to the Kafka update system, and will be called directly
    if the Kafka Internal Queue is disabled."""

    model = dj_tables[table.lower()]
    serializer = dj_serializers[table.lower()]
    pk = model._meta.pk.name

    match method:
        case "create":
            instance = model.objects.create(
                **{
                    c: v
                    for c, v in content.items()
                    if c not in serializer.Meta.relations
                }
            )
            for r in serializer.Meta.relations:
                try:
                    if r in content:
                        getattr(instance, r).set(content[r])
                except Exception as e:
                    print(e)
            instance.save()

        case "update":
            # Must have already validated that the primary key exists and does not change - frontend
            instance = model.objects.get(**{pk: content[pk]})
            content.pop(pk)
            for attr, value in content.items():
                if attr in serializer.Meta.relations:
                    attr_i = getattr(instance, attr)
                    attr_i.set(value)
                else:
                    setattr(instance, attr, value)
            instance.save()

        case "delete":
            model.objects.get(**{pk: content[pk]}).delete()
