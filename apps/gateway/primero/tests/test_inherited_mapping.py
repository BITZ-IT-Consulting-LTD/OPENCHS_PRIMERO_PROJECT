from pathlib import Path

import pytest
import yaml
from django.conf import settings

from primero.mapping import activation
from primero.mapping.engine import build_create
from primero.mapping.hierarchy import coverage, resolve
from primero.models import ClientCredential
from primero.services.reference_sets import parse_rows, save_version

from .factories import referral_body


@pytest.mark.django_db
def test_inheritance_is_pinned_and_child_rules_override(tmp_path):
    source = ClientCredential.objects.create(name="synthetic", key_prefix="syn", key_hash="synthetic")

    def tree(parent):
        data = f"code,label,parent_code\nA,A,\nC,C,\nB,B,{parent}\nD,D,A\nE,E,\n"
        return save_version(source.pk, "categories", parse_rows(data.encode(), "csv"), "uploaded")

    tree("A")
    raw = yaml.safe_load((Path(settings.BASE_DIR) / "primero/config/mock.mapping.yaml").read_text())
    raw["lookup_options"] = {
        "protection_concern": {"reference_set": "categories", "source": "synthetic", "inherit": True}
    }
    rows = raw["lookups"]["protection_concern"]
    rows["A"] = rows.pop("362263")
    rows["D"] = rows.pop("362271")
    path = tmp_path / "mock.yaml"
    path.write_text(yaml.safe_dump(raw))
    active = activation.activate(path, by="editor")
    cfg = activation.active_mapping()
    assert resolve(cfg, "protection_concern", "B").target == "physical_abuse"
    assert resolve(cfg, "protection_concern", "D").target == "sexual_abuse"
    assert resolve(cfg, "protection_concern", "E").origin == "unmapped"
    assert {r["code"]: r["origin"] for r in coverage(cfg, "protection_concern")}["B"] == "inherited"
    case = referral_body(case={"cat_id_1": None, "cat_id_4": "B"})
    assert build_create(case, cfg, "synthetic").payload_bundle["case"]["data"]["protection_concerns"] == [
        "physical_abuse"
    ]
    tree("C")
    activation.clear_cache()
    assert resolve(activation.active_mapping(), "protection_concern", "B").origin == "inherited"
    rows["*"] = rows["D"]
    path.write_text(yaml.safe_dump(raw))
    assert activation.activate(path, by="editor")["hash"] != active["hash"]
    fallback_cfg = activation.active_mapping()
    assert resolve(fallback_cfg, "protection_concern", "B").origin == "fallback"
    trace = build_create(case, fallback_cfg, "synthetic", trace=True).lookup_trace
    assert {"path": "case.cat_id_4", "table": "protection_concern", "origin": "fallback"} in trace
