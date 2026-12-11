import pytest

from primero.mapping import activation
from primero.mapping.config import MappingConfigError
from primero.mapping.hierarchy import coverage_report, resolve
from primero.mapping.transforms import apply_transform
from primero.models import AuditEvent
from primero.services.reference_sets import parse_rows, save_version
from primero.services.workbench import apply, prepared, start

from .test_source_routing import add_source


@pytest.mark.django_db
def test_location_inheritance_and_bulk_edits(settings, admin_user):
    activation.activate(settings.PRIMERO["MAPPING_FILE"], by="synthetic")
    source, _ = add_source("synthetic-location-source")
    rows = parse_rows(b"code,label,parent_code\nC,Country,\nD,District,C\nA,Council A,D\nB,Council B,D\n", "csv")
    ref = save_version(source.pk, "locations", rows, "uploaded")
    draft = start(admin_user)

    def action(name, **details):
        draft.refresh_from_db()
        return apply(
            draft.pk, admin_user, {"action": name, "revision": str(draft.revision), "table": "location", **details}
        )

    action("tree", refsets=[ref.pk], inherit=True)
    draft.refresh_from_db()
    draft.options = {"location": {"STATE_DISTRICT": "Synthetic target district", "STATE_OTHER": "Synthetic other"}}
    draft.save(update_fields=["options"])
    count = AuditEvent.objects.filter(event_type="mapping_workbench").count()
    action(
        "rows",
        rows=[{"code": code, "target": "STATE_DISTRICT"} for code in ("D", "A")],
        reference="Synthetic approval",
        confirm=True,
    )
    assert AuditEvent.objects.filter(event_type="mapping_workbench").count() == count + 1
    event = AuditEvent.objects.filter(event_type="mapping_workbench").latest("id")
    assert event.data["fields"] == ["D", "A"]
    assert event.data["count"] == 2
    draft.refresh_from_db()
    cfg = prepared(draft)[0]
    report = coverage_report(cfg, "location")
    assert {row["openchs_code"] for row in report["orphans"]} == {"LS-CC-07"}
    assert [row["code"] for row in report["redundant"]] == ["A"]
    assert apply_transform("lookup:location", "B", cfg) == "STATE_DISTRICT"
    assert cfg.lookups["location"]["D"]["expected_label"] == "Synthetic target district"
    before = draft.content
    version = draft.revision
    with pytest.raises(MappingConfigError, match="change a mapping result"):
        action("remove_redundant", codes=["A", "D"])
    draft.refresh_from_db()
    assert (draft.content, draft.revision) == (before, version)
    action("remove_redundant")
    draft.refresh_from_db()
    assert draft.revision == version + 1
    assert resolve(prepared(draft)[0], "location", "A").origin == "inherited"
    action("remove_rows", codes=["LS-CC-07"])
    draft.refresh_from_db()
    assert not coverage_report(prepared(draft)[0], "location")["orphans"]
