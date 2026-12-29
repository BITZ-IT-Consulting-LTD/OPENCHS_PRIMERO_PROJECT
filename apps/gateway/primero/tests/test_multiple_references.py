import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from primero.mapping.config import MappingConfigError, build_mapping
from primero.mapping.hierarchy import resolve
from primero.services.connection_config import reference_values
from primero.services.openchs_reference import fetch_tree
from primero.services.reference_sets import ReferenceError

from .test_source_routing import add_source


def mapping_with(option):
    base = Path(__file__).parents[1] / "config/mock.mapping.yaml"
    mapping = yaml.safe_load(base.read_bytes())
    mapping["lookup_options"] = {"protection_concern": option}
    return yaml.safe_dump(mapping, sort_keys=True).encode(), lambda name: (base.parent / name).read_bytes()


def tree(name, code, children=(), source="synthetic-source"):
    rows = [{"code": code, "label": "Synthetic root", "parent_code": "", "level": 0}]
    rows.extend({"code": child, "label": child, "parent_code": code, "level": 1} for child in children)
    return {"source": source, "name": name, "version": 1, "rows": rows}


def test_single_tree_hash_and_snapshot_stay_identical():
    raw, read = mapping_with({"reference_set": "synthetic-taxonomy", "version": 1, "inherit": True})
    pinned = {"protection_concern": tree("synthetic-taxonomy", "SYNTHETIC-ROOT")}
    cfg, _ = build_mapping(raw, read, pinned_trees=pinned)
    assert cfg.hash == "99f0f2ae0462b4aeb8d5d9a5e4b70f38b478c5655a5f1e2c725cfd89b9ff2c42"
    assert cfg.pinned_reference_trees == pinned


def test_two_trees_inherit_and_reject_duplicate_codes_and_cycles():
    name = "protection_concern"
    raw, read = mapping_with({"trees": [{"reference_set": "old"}, {"reference_set": "older"}], "inherit": True})
    first = tree("old", "362263", ["CHILD-A"])
    second = tree("older", "362420", ["CHILD-B"])
    cfg, _ = build_mapping(raw, read, pinned_trees={name: [first, second]})
    assert resolve(cfg, name, "CHILD-A").origin == "inherited"
    assert cfg.parents[name]["CHILD-B"] == "362420"
    second["rows"][1]["code"] = "CHILD-A"
    with pytest.raises(MappingConfigError, match="CHILD-A.*old.*older"):
        build_mapping(raw, read, pinned_trees={name: [first, second]})
    second["rows"][1]["code"] = "CHILD-B"
    first["rows"][0]["parent_code"] = "CHILD-B"
    second["rows"][0]["parent_code"] = "CHILD-A"
    with pytest.raises(MappingConfigError, match="cycle"):
        build_mapping(raw, read, pinned_trees={name: [first, second]})


@pytest.mark.django_db
@pytest.mark.parametrize("duplicate", [False, True])
def test_multi_root_refresh_preserves_paging_and_rejects_duplicate_codes(settings, monkeypatch, duplicate):
    from primero.models import ReferenceConnection

    source, _ = add_source("synthetic-root-source")
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"reference.test"})
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("reference.test", "SYNTH_SOURCE_CREDENTIAL")})
    monkeypatch.setenv("SYNTH_SOURCE_CREDENTIAL", "synthetic-root-test-value")
    values = reference_values(
        {
            "source": source.name,
            "name": "categories",
            "base_url": "https://reference.test",
            "roots": ["1", "2"],
            "refresh_minutes": 60,
            "enabled": True,
            "connection": {"secret_env": "SYNTH_SOURCE_CREDENTIAL"},
        }
    )
    connection = ReferenceConnection.objects.create(**values)
    assert connection.roots == ["1", "2"]
    proposal = {
        "source": source.name,
        "name": "categories",
        "base_url": "https://reference.test",
        "refresh_minutes": 120,
        "enabled": True,
        "connection": {"secret_env": "SYNTH_SOURCE_CREDENTIAL"},
    }
    assert reference_values(proposal)["roots"] == ["1", "2"]
    script = {
        "/categories/1": {
            "categories": [["1", "", "", "", "", "Root A", "Root A"]],
            "subcategories": [],
            "subcategories_ctx": [[0, 100, 0, 0, 1]],
        },
        "/subcategories/?category_id_=1&_o=0&_c=100": {
            "subcategories": [["3", "", "", "", "", "Child A", "", "", "1"]]
        },
        "/categories/2": {
            "categories": [["2", "", "", "", "", "Root B", "Root B"]],
            "subcategories": [[("3" if duplicate else "4"), "", "", "", "", "Child B", "", "", "2"]],
        },
        "/categories/3": {"subcategories": []},
        "/categories/4": {"subcategories": []},
    }
    session = MagicMock()
    session.__enter__.return_value = session

    def get(url, **kwargs):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 200
        response.iter_content.return_value = [json.dumps(script[url.removeprefix("https://reference.test")]).encode()]
        return response

    session.get.side_effect = get
    monkeypatch.setattr("primero.services.openchs_reference.requests.Session", lambda: session)
    if duplicate:
        with pytest.raises(ReferenceError, match="duplicate"):
            fetch_tree(source.pk, "1", configured=connection)
    else:
        assert [row["code"] for row in fetch_tree(source.pk, "1", configured=connection)] == ["1", "2", "3", "4"]
