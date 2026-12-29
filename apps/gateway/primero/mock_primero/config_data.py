"""Synthetic Primero configuration served by the mock: forms, lookups, locations, recipients.

Shaped like Primero API v2 responses and consistent with `config/mock.mapping.yaml`, so
the drift check passes against the mock. Every ID and label here is invented.
"""

MODULE = "primeromodule-cp"


def _en(text):
    return {"en": text}


def _field(name, type_="text_field", *, required=False, source=None, multi=False, label=None):
    field = {
        "name": name,
        "type": type_,
        "display_name": _en(label or name.replace("_", " ").capitalize()),
        "required": required,
        "visible": True,
    }
    if source:
        field["option_strings_source"] = source
    if multi:
        field["multi_select"] = True
    return field


def _form(unique_id, fields, *, nested=False):
    return {
        "unique_id": unique_id,
        "name": _en(unique_id.replace("_", " ").capitalize()),
        "parent_form": "case",
        "module_ids": [MODULE],
        "is_nested": nested,
        "visible": not nested,
        "fields": fields,
    }


FORMS = [
    _form(
        "basic_identity",
        [
            _field("name_first", required=True),
            _field("name_middle"),
            _field("name_last", required=True),
            _field("sex", "select_box", required=True, source="lookup lookup-gender"),
            _field("age", "numeric_field", required=True),
            _field("estimated", "tick_box"),
            _field("date_of_birth", "date_field"),
            _field("location_current", "select_box", source="Location"),
            _field("telephone_current"),
            _field("national_id_no"),
            _field("other_org_reference_no"),
        ],
    ),
    _form("reporter_details", [_field("reporter_phone")]),
    _form(
        "protection_concern_details",
        [_field("protection_concerns", "select_box", source="lookup lookup-protection-concerns", multi=True)],
    ),
    _form(
        "consent",
        [
            _field("consent_for_services", "tick_box"),
            _field("disclosure_other_orgs", "tick_box"),
            _field("legitimate_basis", "select_box", source="lookup lookup-legitimate-basis", multi=True),
        ],
    ),
    _form("notes", [_field("notes_section", "subform")]),
    _form("notes_section", [_field("note_subject"), _field("note_text", "textarea")], nested=True),
    _form("services", [_field("services_section", "subform")]),
    _form(
        "services_section",
        [_field("service_type", "select_box", source="lookup lookup-service-type"), _field("service_referral_notes")],
        nested=True,
    ),
    # A form for another module: the drift check must ignore it.
    {**_form("gbv_only", [_field("gbv_field")]), "module_ids": ["primeromodule-gbv"]},
]


def _lookup(lookup_id, unique_id, values):
    return {
        "id": lookup_id,
        "unique_id": unique_id,
        "name": _en(unique_id),
        "values": [{"id": value_id, "display_text": _en(label)} for value_id, label in values],
    }


def lookups(label_changed: bool = False) -> list[dict]:
    """`label_changed` simulates a Primero administrator relabelling an option."""
    physical = "Domestic violence" if label_changed else "Physical abuse"
    return [
        _lookup(1, "lookup-gender", [("male", "Male"), ("female", "Female"), ("other", "Other")]),
        _lookup(
            2,
            "lookup-protection-concerns",
            [("physical_abuse", physical), ("sexual_abuse", "Sexual abuse"), ("neglect", "Neglect")],
        ),
        _lookup(3, "lookup-legitimate-basis", [("consent", "Consent"), ("vital_interests", "Vital interests")]),
        _lookup(
            4,
            "lookup-service-type",
            [
                ("child_protection_service", "Child protection"),
                ("psychosocial_service", "Psychosocial support"),
                ("health_medical_service", "Health and medical care"),
                ("family_tracing_service", "Family tracing and reunification"),
                ("legal_assistance_service", "Legal assistance"),
            ],
        ),
    ]


LOCATIONS = [
    {"id": 1, "code": "LS", "type": "country", "disabled": False, "name": _en("Synthetic country")},
    {"id": 2, "code": "LS01", "type": "district", "disabled": False, "name": _en("Synthetic district 1")},
    {"id": 3, "code": "LS0107", "type": "council", "disabled": False, "name": _en("Synthetic council 7")},
    {"id": 4, "code": "LS0199", "type": "council", "disabled": True, "name": _en("Synthetic council (disabled)")},
]

# Shape of `GET /users/refer-to` upstream: no full_name, `agency` is the agency's unique_id (a string).
RECIPIENTS = [
    {
        "id": 7,
        "user_name": "mock.case.worker",
        "code": "MK7",
        "position": "Synthetic case worker",
        "location": "LS01",
        "agency": "agency-synthetic",
        "disabled": False,
        "services": ["child_protection_service", "psychosocial_service"],
    },
]
