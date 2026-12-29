"""Edge cases of the routing, envelope, connection-configuration and reference-vocabulary services.

Synthetic data only. Hosts are *.test; HTTP is replaced by in-process fakes, so nothing reaches a network.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError

from primero.api.errors import ApiError
from primero.connectors.auth import bearer_headers
from primero.enums import OperationType
from primero.models import Alert, AuditEvent, ClientCredential, ConfigChange, Destination, ReferenceConnection, Route
from primero.services import openchs_reference as ocr
from primero.services.connection_config import (
    approve,
    destination_values,
    prepare,
    reference_values,
    reject_inline_credentials,
    route_values,
)
from primero.services.envelope import OPENCHS_ID_PATTERN, envelope_profile, wire_profile
from primero.services.reference_json import _next_page, fetch_json_tree, tree_options
from primero.services.reference_sets import LIMIT, ReferenceError, parse_rows, save_version, validate_rows

from .test_rest_connector import proposal
from .test_source_routing import add_route, add_source

TOKEN_ENV = "SYNTHETIC_REFERENCE_TOKEN"


def open_alert(key):
    return Alert.objects.filter(dedup_key=key, resolved_at__isnull=True).exists()


# -- envelope profiles -----------------------------------------------------------------------


def test_default_profile_is_the_openchs_profile():
    """No configuration means the OPENCHS profile: ABR identifier, its grammar, and required consent."""
    profile = envelope_profile()
    assert profile == wire_profile(None) == envelope_profile({})
    assert profile.name == "openchs"
    assert profile.required == frozenset({"reporter_anonymous"})
    assert (profile.identifier_field, profile.identifier_pattern) == ("abr_id", OPENCHS_ID_PATTERN)
    assert profile.consent_required is True and profile.allow_vital_interests is True


def test_generic_profile_with_its_own_identifier_and_no_consent():
    """A generic profile may name its own identifier with a bounded regex and waive consent."""
    profile = envelope_profile(
        {
            "name": "generic",
            "identifier_field": "case_ref",
            "identifier_pattern": "^LS-[0-9]{4,8}$",
            "required": ["case_ref", "emergency"],
            "consent": "not_applicable",
            "allow_vital_interests": False,
        }
    )
    assert profile.required == frozenset({"case_ref", "emergency"})
    assert profile.identifier_pattern == "^LS-[0-9]{4,8}$"
    assert profile.consent_required is False and profile.allow_vital_interests is False
    assert envelope_profile({"name": "generic"}).identifier_field == ""


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ("openchs", "supported envelope profile fields"),
        ({"unknown": True}, "supported envelope profile fields"),
        ({"name": "custom"}, "OPENCHS or generic"),
        ({"name": "generic", "identifier_field": "consent"}, "dedicated identifier field"),
        ({"name": "generic", "identifier_field": "emergency"}, "dedicated identifier field"),
        ({"name": "generic", "identifier_field": "1st"}, "dedicated identifier field"),
        ({"name": "generic", "identifier_field": 7}, "dedicated identifier field"),
        ({"name": "generic", "required": ["narrative"]}, "supported required envelope fields"),
        ({"name": "generic", "required": "emergency"}, "supported required envelope fields"),
        ({"consent": "maybe"}, "consent policy"),
        ({"allow_vital_interests": "yes"}, "consent policy"),
        ({"consent": "not_applicable"}, "OPENCHS profile requires consent"),
        ({"name": "generic", "identifier_pattern": "^A$"}, "requires an identifier field"),
        ({"name": "generic", "identifier_field": "ref", "identifier_pattern": 5}, "requires an identifier field"),
    ],
)
def test_profile_refusals(config, message):
    """Unknown keys, clashing identifier fields, unsupported requirements and consent waivers are refused."""
    with pytest.raises(ValueError, match=message):
        envelope_profile(config)


@pytest.mark.parametrize(
    ("pattern", "message"),
    [
        ("A" * 129, "short identifier regex"),
        ("^(A|B)$", "literal characters, classes and bounded repetitions"),
        ("^A+$", "literal characters, classes and bounded repetitions"),
        ("^A{5,2}$", "repetition bounds from 0 to 64"),
        ("^A{65}$", "repetition bounds from 0 to 64"),
        ("^A{1,3}B{1,3}$", "at most one variable-width segment"),
        ("^[z-a]$", "Invalid identifier regex"),
    ],
)
def test_identifier_regex_grammar_is_bounded(pattern, message):
    """Identifier regexes are limited to literals, classes and bounded repetitions with one variable segment."""
    with pytest.raises(ValueError, match=message):
        envelope_profile({"name": "generic", "identifier_field": "ref", "identifier_pattern": pattern})


# -- reference sets --------------------------------------------------------------------------


def test_parse_rows_reads_json_and_csv_with_bom_and_levels():
    """CSV (with or without BOM) and JSON give the same rows, sorted by code with their tree level."""
    rows = [
        {"code": "C", "label": "Grandchild", "parent_code": "B"},
        {"code": "A", "label": "Root", "parent_code": None},
        {"code": "B", "label": "Child", "parent_code": "A"},
    ]
    from_json = parse_rows(json.dumps(rows).encode(), "json")
    from_csv = parse_rows(b"\xef\xbb\xbfcode,label,parent_code\nC,Grandchild,B\nA,Root,\nB,Child,A\n", "csv")
    assert from_json == from_csv
    assert [(r["code"], r["parent_code"], r["level"]) for r in from_json] == [
        ("A", "", 0),
        ("B", "A", 1),
        ("C", "B", 2),
    ]


@pytest.mark.parametrize(
    ("blob", "fmt", "message"),
    [
        (b"x" * (LIMIT + 1), "csv", "too large"),
        (b"code,label\nA,Root\n", "csv", "Expected CSV columns"),
        (b"code,label,parent_code\nA,Root,\n", "xml", "Choose CSV or JSON"),
        (b"\xff\xfe\x00", "csv", "Invalid reference file"),
        (b"[{", "json", "Invalid reference file"),
        (b"[]", "json", "non-empty list"),
        (b'{"code": "A"}', "json", "non-empty list"),
        (b'[{"code": "A", "label": "Root", "parent_code": "", "extra": 1}]', "json", "Invalid columns in row 1"),
        (b'[{"code": " A", "label": "Root", "parent_code": ""}]', "json", "Invalid or duplicate reference in row 1"),
        (b'[{"code": "A", "label": "", "parent_code": ""}]', "json", "Invalid or duplicate reference in row 1"),
        (b'[{"code": "A", "label": "Root", "parent_code": 3}]', "json", "Invalid or duplicate reference in row 1"),
    ],
)
def test_parse_rows_refusals(blob, fmt, message):
    """Oversized, malformed or mis-shaped reference files are refused whole, never partially imported."""
    with pytest.raises(ReferenceError, match=message):
        parse_rows(blob, fmt)


def test_validate_rows_refuses_more_than_the_row_limit(monkeypatch):
    """A tree above MAX_ROWS is refused."""
    monkeypatch.setattr("primero.services.reference_sets.MAX_ROWS", 2)
    rows = [{"code": c, "label": c, "parent_code": ""} for c in "ABC"]
    with pytest.raises(ReferenceError, match="row limit"):
        validate_rows(rows)


@pytest.mark.django_db
@pytest.mark.parametrize("name", ["", "has space", "x" * 81, "dot.name"])
def test_save_version_refuses_an_invalid_name(name):
    """Reference set names are 1 to 80 letters, digits, hyphens or underscores."""
    source = ClientCredential.objects.create(name="names", key_prefix="names", key_hash="synthetic")
    rows = validate_rows([{"code": "A", "label": "Root", "parent_code": ""}])
    with pytest.raises(ReferenceError, match="Invalid reference set name"):
        save_version(source.pk, name, rows, "uploaded")


# -- JSON reference trees --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "root", "message"),
    [
        ({"items": "items"}, "", "JSON tree path"),
        ({"path": "/items", "unknown": "x"}, "", "JSON tree path"),
        ([], "", "JSON tree path"),
        ({"path": "/items", "code": 1}, "", "Use text for paths"),
        ({"path": "/items", "children_path": "/children"}, "", "local path templates"),
        ({"path": "https://other.test/items"}, "", "local path templates"),
        ({"path": "/items/{root}"}, "bad root!", "root is invalid for a path"),
        ({"path": "/items", "code": "a..b"}, "", "valid JSON field paths"),
        ({"path": "/items", "page_parameter": "page", "next_link": "next"}, "", "one pagination method"),
        ({"path": "/items", "page_parameter": "1page"}, "", "one pagination method"),
        ({"path": "/items", "page_cap": 0}, "", "one pagination method"),
        ({"path": "/items", "page_cap": 101}, "", "one pagination method"),
        ({"path": "/items", "page_cap": True}, "", "one pagination method"),
    ],
)
def test_tree_options_refusals(options, root, message):
    """JSON tree options must be local templates, valid selectors and one bounded pagination method."""
    with pytest.raises(ReferenceError, match=message):
        tree_options(options, root)


def test_tree_options_fill_defaults():
    """Omitted selectors default to code, label and parent_code, with a page cap of 20."""
    values = tree_options({"path": "/items/{root}"}, "ROOT-1")
    assert (values["code"], values["label"], values["parent"], values["page_cap"]) == (
        "code",
        "label",
        "parent_code",
        20,
    )


@pytest.mark.parametrize(
    "target",
    ["/items?page=2 ", "\\\\other.test/items", "x" * 1025, 7, "https://[::1/items", "/other", "#fragment"],
)
def test_next_link_must_stay_on_the_approved_endpoint(target):
    """A next link that is malformed, leaves the endpoint path or host, or carries a fragment is refused."""
    with pytest.raises(ReferenceError, match="next link"):
        _next_page("https://vocabulary.test/items", target, "https://vocabulary.test/items")


def test_next_link_may_change_only_the_query():
    """A relative next link on the same endpoint is followed."""
    assert (
        _next_page("https://vocabulary.test/items", "?after=A", "https://vocabulary.test/items")
        == "https://vocabulary.test/items?after=A"
    )


def test_tree_pagination_refuses_a_repeated_page():
    """A next link that points back to a page already read ends the crawl with an error, not a loop."""
    options = {"path": "/items", "items": "items", "next_link": "next"}
    with pytest.raises(ReferenceError, match="repeated a page"):
        fetch_json_tree("https://vocabulary.test", "", options, lambda url: {"items": [], "next": "/items"})


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"rows": []}, "item list is missing"),
        ({"items": [{"code": 1, "label": "Root"}]}, "text codes and labels"),
        ({"items": [{"code": "A", "label": "Root"}, {"code": "A", "label": "Again"}]}, "duplicate"),
    ],
)
def test_tree_items_must_be_a_list_of_unique_text_codes(document, message):
    """Missing item lists, non-text codes and duplicate codes are refused."""
    with pytest.raises(ReferenceError, match=message):
        fetch_json_tree("https://vocabulary.test", "", {"path": "/items", "items": "items"}, lambda url: document)


def test_tree_child_under_the_wrong_parent_is_refused():
    """An item listed under one parent but claiming another is refused."""
    documents = {
        "/root": [{"code": "A", "label": "Root", "parent_code": ""}],
        "/children/A": [{"code": "B", "label": "Child", "parent_code": "Z"}],
    }
    with pytest.raises(ReferenceError, match="duplicate or excessive"):
        fetch_json_tree("", "", {"path": "/root", "children_path": "/children/{parent}"}, documents.__getitem__)


def test_tree_code_unsafe_in_a_child_path_is_refused():
    """A code that cannot be placed in the child path is refused before any child request."""
    documents = {"/root": [{"code": "A/B", "label": "Root"}]}
    with pytest.raises(ReferenceError, match="invalid for a child path"):
        fetch_json_tree("", "", {"path": "/root", "children_path": "/c/{parent}", "parent": ""}, documents.__getitem__)


def test_tree_root_only_reads_one_page_unvalidated():
    """`root_only` reads only the first root page and does not follow pages or children."""
    reads = []

    def read(url):
        reads.append(url)
        return {"items": [{"code": "A", "label": "Root"}], "next": "?page=2"}

    options = {"path": "/items", "items": "items", "next_link": "next", "children_path": "/c/{parent}", "parent": ""}
    rows = fetch_json_tree("https://vocabulary.test", "", options, read, root_only=True)
    assert rows == [{"code": "A", "label": "Root", "parent_code": ""}]
    assert reads == ["https://vocabulary.test/items"]


# -- OPENCHS reference fetching --------------------------------------------------------------


def _response(body, status=200):
    response = MagicMock()
    response.__enter__.return_value = response
    response.status_code = status
    response.iter_content.return_value = [body if isinstance(body, bytes) else json.dumps(body).encode()]
    return response


def _child(code, parent):
    return [code, "", "", "", "", f"Category {code}", "", "", parent]


ROOT = ["1", "", "", "", "", "Root", "Root"]


@pytest.fixture
def legacy_reference(settings):
    settings.OPENCHS_REFERENCE = {"source_id": "synthetic", "base_url": "https://reference.test", "token": "synthetic"}


def fetch_with(*responses):
    with patch("primero.services.openchs_reference.requests.Session") as sessions:
        session = sessions.return_value.__enter__.return_value
        session.get.side_effect = list(responses)
        return ocr.fetch_tree("synthetic", "1"), session


def test_legacy_fetch_takes_a_numeric_root_only():
    """The legacy path refuses a non-numeric root before any request."""
    with pytest.raises(ReferenceError, match="Invalid reference root"):
        ocr.fetch_tree("synthetic", "../1")


@pytest.mark.parametrize(
    "override",
    [
        {"base_url": "http://reference.test"},
        {"base_url": "https://user@reference.test"},
        {"base_url": "https://reference.test?x=1"},
        {"token": ""},
        {"source_id": "another"},
    ],
)
def test_legacy_connection_must_be_https_with_a_token_for_this_source(settings, override):
    """The legacy settings need HTTPS without credentials or query, a token, and this source's ID."""
    settings.OPENCHS_REFERENCE = {
        "source_id": "synthetic",
        "base_url": "https://reference.test",
        "token": "synthetic",
        **override,
    }
    with pytest.raises(ReferenceError, match="HTTPS reference connection"):
        ocr.fetch_tree("synthetic", "1")


@pytest.mark.parametrize(
    ("documents", "message"),
    [
        ([{"subcategories": "none"}], "Invalid reference response"),
        ([[1, 2]], "Invalid reference response"),
        ([{"categories": [], "subcategories": []}], "did not identify the requested root"),
        ([{"categories": [ROOT], "subcategories": [["2", "x"]]}], "Invalid reference row"),
        ([{"categories": [ROOT], "subcategories": [_child("2", "9")]}], "duplicate or excessive"),
        ([{"categories": [ROOT], "subcategories": [_child("x2", "1")]}], "duplicate or excessive"),
        (
            [{"categories": [ROOT], "subcategories": [], "subcategories_ctx": [["0", "1", "1", "1", "20001"]]}],
            "duplicate or excessive",
        ),
        (
            [
                {
                    "categories": [ROOT],
                    "subcategories": [_child("2", "1"), _child("3", "1")],
                    "subcategories_ctx": [["0", "2", "1", "2", "1"]],
                }
            ],
            "more child rows than it declared",
        ),
        ([b"not json"], "Could not read the reference tree"),
    ],
)
def test_legacy_tree_refuses_malformed_responses(legacy_reference, documents, message):
    """Malformed, mis-parented, over-declared or non-JSON responses are refused with a fixed message."""
    with pytest.raises(ReferenceError, match=message):
        fetch_with(*[_response(doc) for doc in documents])


def test_legacy_tree_refuses_a_non_200_answer(legacy_reference):
    """Any status other than 200 is a refusal naming only the status."""
    with pytest.raises(ReferenceError, match="returned HTTP 503"):
        fetch_with(_response({}, status=503))


def test_legacy_tree_network_failure_is_a_reference_error(legacy_reference):
    """A transport failure becomes one fixed ReferenceError message."""
    with pytest.raises(ReferenceError, match="Could not read the reference tree"):
        fetch_with(requests.ConnectionError("synthetic"))


def test_legacy_tree_refuses_an_oversized_response(legacy_reference):
    """A response over the size limit is refused while it streams."""
    with pytest.raises(ReferenceError, match="too large"):
        fetch_with(_response(b" " * (LIMIT + 1)))


def test_reference_read_stops_when_the_budget_runs_out_mid_response(monkeypatch):
    """A response that trickles past the refresh deadline is cut off between chunks."""
    clock = iter([0, 10])
    monkeypatch.setattr(ocr, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    session = MagicMock()
    session.get.return_value = _response(b"{}")
    with pytest.raises(ReferenceError, match="time budget"):
        ocr._read_category(session, "https://reference.test/categories/1", None, 0, deadline=5)


def test_legacy_tree_sends_the_bearer_token_without_redirects(legacy_reference):
    """The legacy tree is read level by level with the configured token and never follows a redirect."""
    rows, session = fetch_with(
        _response({"categories": [ROOT], "subcategories": [_child("2", "1")]}),
        _response({"subcategories": []}),
    )
    assert [(r["code"], r["level"]) for r in rows] == [("1", 0), ("2", 1)]
    assert [call.args[0] for call in session.get.call_args_list] == [
        "https://reference.test/categories/1",
        "https://reference.test/categories/2",
    ]
    assert all(call.kwargs["allow_redirects"] is False for call in session.get.call_args_list)
    session.headers.update.assert_called_once_with(bearer_headers("synthetic"))


def test_reference_auth_refuses_unknown_fields():
    """Only the outbound authentication settings are accepted for a reference connection."""
    with pytest.raises(ReferenceError, match="Unsupported reference authentication field"):
        ocr.reference_auth("https://reference.test", {"password": "synthetic"})


@pytest.mark.parametrize(
    ("root", "minutes", "fmt", "config", "message"),
    [
        ("1", 59, "openchs", None, "60 to 10080"),
        ("1", 10081, "openchs", None, "60 to 10080"),
        ("1", "60", "openchs", None, "60 to 10080"),
        ("1" * 33, 60, "openchs", None, "60 to 10080"),
        ("A", 60, "openchs", None, "OPENCHS numeric root"),
        ("1", 60, "openchs", {"path": "/x"}, "OPENCHS numeric root"),
        ("1", 60, "csv", None, "OPENCHS numeric root"),
        ("A", 60, "json_tree", {"items": "x"}, "JSON tree path"),
    ],
)
def test_validate_schedule_refusals(root, minutes, fmt, config, message):
    """Roots, refresh intervals and formats outside the documented bounds are refused."""
    with pytest.raises(ReferenceError, match=message):
        ocr.validate_schedule(root, minutes, fmt, config)


@pytest.mark.parametrize(
    ("roots", "fmt"),
    [
        ([], "openchs"),
        (["1", "1"], "openchs"),
        ([str(i) for i in range(21)], "openchs"),
        ([1], "openchs"),
        ("1", "openchs"),
        (["A", "B"], "json_tree"),
    ],
)
def test_validate_roots_refusals(roots, fmt):
    """Roots must be 1 to 20 distinct strings, and exactly one for a JSON tree."""
    with pytest.raises(ReferenceError, match="distinct approved roots"):
        ocr.validate_roots(roots, 60, fmt, {"path": "/items"} if fmt == "json_tree" else None)


@pytest.fixture
def reference_policy(settings, monkeypatch):
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"reference.test"})
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("reference.test", TOKEN_ENV)})
    monkeypatch.setenv(TOKEN_ENV, "synthetic-local-value")
    monkeypatch.setattr("primero.connectors.endpoint_policy.resolve_checked", lambda *_: ["192.0.2.1"])


@pytest.fixture
def connection(reference_policy):
    source = ClientCredential.objects.create(name="ref-source", key_prefix="refsrc", key_hash="synthetic")
    return ReferenceConnection.objects.create(
        source=source,
        name="categories",
        base_url="https://reference.test",
        root="1",
        roots=["1"],
        secret_env=TOKEN_ENV,
        refresh_minutes=60,
    )


@pytest.mark.django_db
def test_fetch_refuses_another_sources_or_a_disabled_connection(connection):
    """A configured connection is used only for its own source and only while enabled."""
    other = ClientCredential.objects.create(name="other", key_prefix="other", key_hash="synthetic")
    with pytest.raises(ReferenceError, match="source's reference connection"):
        ocr.fetch_tree(other.pk, "1", configured=connection)
    connection.enabled = False
    with pytest.raises(ReferenceError, match="source's reference connection"):
        ocr.fetch_tree(connection.source_id, "1", configured=connection)


@pytest.mark.django_db
def test_configured_fetch_needs_its_credential(connection, monkeypatch):
    """Without the read-only credential in the environment nothing is requested."""
    monkeypatch.delenv(TOKEN_ENV)
    with patch("primero.services.openchs_reference.requests.Session") as sessions:
        with pytest.raises(ReferenceError, match="read-only reference credential"):
            ocr.fetch_tree(connection.source_id, "1", configured=connection)
        sessions.assert_not_called()


@pytest.mark.django_db
def test_connection_test_reads_the_root_without_descending(connection):
    """Testing a connection reads the root and its first children, never the grandchildren, and stores nothing."""
    from primero.models import ReferenceSet

    with patch("primero.services.openchs_reference.requests.Session") as sessions:
        get = sessions.return_value.__enter__.return_value.get
        get.side_effect = [_response({"categories": [ROOT], "subcategories": [_child("2", "1")]})]
        ocr.test_reference_connection(connection)
    assert [call.args[0] for call in get.call_args_list] == ["https://reference.test/categories/1"]
    assert not ReferenceSet.objects.exists()


@pytest.mark.django_db
def test_refresh_failure_opens_the_configuration_alert_and_success_resolves_it(connection, monkeypatch):
    """A failed refresh raises `reference_configuration` and re-raises; the next good refresh resolves it."""
    key = f"reference_configuration:{connection.pk}"

    def failing(*_a, **_k):
        raise ReferenceError("Could not read the reference tree.")

    monkeypatch.setattr(ocr, "fetch_tree", failing)
    with pytest.raises(ReferenceError):
        ocr.refresh(connection)
    assert open_alert(key)
    rows = parse_rows(b"code,label,parent_code\n1,Root,\n", "csv")
    monkeypatch.setattr(ocr, "fetch_tree", lambda *_a, **_k: rows)
    assert ocr.refresh(connection) == "version 1, 1 codes, 0 mapped codes removed"
    assert not open_alert(key)


@pytest.mark.django_db
def test_refresh_discards_a_result_when_the_connection_changed_meanwhile(connection, monkeypatch):
    """If the connection is disabled while its tree is fetched, the result is not stored."""
    from primero.models import ReferenceSet

    def fetch_while_disabled(*_a, **_k):
        ReferenceConnection.objects.filter(pk=connection.pk).update(enabled=False)
        return parse_rows(b"code,label,parent_code\n1,Root,\n", "csv")

    monkeypatch.setattr(ocr, "fetch_tree", fetch_while_disabled)
    assert ocr.refresh(connection) == "configuration changed"
    assert not ReferenceSet.objects.exists()


@pytest.mark.django_db
def test_refresh_ignores_an_active_pointer_whose_snapshot_is_missing(connection, monkeypatch):
    """A mapping pointer without a stored snapshot cannot block a refresh or raise a drift alert."""
    from primero.mapping import activation
    from primero.models import GatewayState

    GatewayState.objects.update_or_create(key=activation.ACTIVE_KEY, defaults={"value": {"hash": "0" * 64}})
    rows = parse_rows(b"code,label,parent_code\n1,Root,\n", "csv")
    monkeypatch.setattr(ocr, "fetch_tree", lambda *_a, **_k: rows)
    assert ocr.refresh(connection).endswith("0 mapped codes removed")
    assert not open_alert(f"reference_drift:{connection.pk}")


# -- routes ----------------------------------------------------------------------------------


@pytest.fixture
def rest_policy(settings, monkeypatch):
    settings.GATEWAY_DESTINATION_ALLOWED_HOSTS = frozenset({"destination.test"})
    monkeypatch.setattr("primero.connectors.endpoint_policy.resolve_checked", lambda *_: ["192.0.2.1"])


@pytest.fixture
def routed(settings, rest_policy):
    """A routing-enabled source with an approved REST route."""
    source, _ = add_source("routed")
    destination = Destination.objects.create(**proposal(settings))
    return add_route(source, "synthetic-route", destination)


@pytest.mark.django_db
def test_legacy_route_is_created_once_and_refused_when_disabled():
    """The legacy route is created on first use; a disabled one answers 503 not_ready."""
    from primero.services.routes import legacy_route

    source = ClientCredential.objects.create(name="legacy", key_prefix="legacy", key_hash="synthetic")
    route = legacy_route(source, "health_medical_service")
    assert route.legacy and route.destination_id == "primero-lesotho"
    assert legacy_route(source, "health_medical_service").pk == route.pk
    Route.objects.filter(pk=route.pk).update(enabled=False)
    with pytest.raises(ApiError) as refused:
        legacy_route(source, "health_medical_service")
    assert (refused.value.status_code, refused.value.error_code) == (503, "not_ready")


@pytest.mark.django_db
def test_source_contract_mismatch_is_forbidden_and_alerted(settings):
    """A source on another contract version or environment gets 403 and an alert; a fixed source clears it."""
    from primero.services.routes import require_source_contract

    source, _ = add_source("contract")
    key = f"source_configuration:{source.pk}"
    source.contract_version = 2
    with pytest.raises(ApiError) as refused:
        require_source_contract(source)
    assert (refused.value.status_code, refused.value.error_code) == (403, "forbidden")
    assert open_alert(key)
    source.contract_version = 1
    source.environment = "another-environment"
    with pytest.raises(ApiError):
        require_source_contract(source)
    source.environment = settings.PRIMERO["ENVIRONMENT"]
    require_source_contract(source)
    assert not open_alert(key)


@pytest.mark.django_db
def test_route_envelope_falls_back_to_openchs_unless_a_route_is_named(routed):
    """Without routing, or with no usable route code, the OPENCHS profile applies; a named route uses its own."""
    from primero.services.routes import route_envelope

    routed.envelope_profile = {"name": "generic"}
    routed.save(update_fields=["envelope_profile"])
    source = routed.source
    openchs = wire_profile(None)
    assert route_envelope(None, {"route_code": routed.code}) == openchs
    assert route_envelope(source, ["not", "a", "dict"]) == openchs
    assert route_envelope(source, {"route_code": 7}) == openchs
    assert route_envelope(source, {"route_code": "x" * 65}) == openchs
    assert route_envelope(source, {"service_code": f" {routed.code} "}).name == "generic"
    source.routing_enabled = False
    assert route_envelope(source, {"route_code": routed.code}) == openchs


@pytest.mark.django_db
def test_primero_route_without_consent_is_not_ready_and_alerted(settings, rest_policy):
    """A Primero route whose profile waives consent answers 503 and raises `route_configuration`."""
    from primero.services.routes import checked_profile

    source, _ = add_source("consentless")
    destination = Destination.objects.create(
        code="primero-configured",
        name="Configured Primero",
        connector_type="primero",
        enabled=True,
        environment=settings.PRIMERO["ENVIRONMENT"],
    )
    route = add_route(source, "no-consent", destination)
    route.envelope_profile = {"name": "generic", "consent": "not_applicable"}
    with pytest.raises(ApiError) as refused:
        checked_profile(route)
    assert (refused.value.status_code, refused.value.error_code) == (503, "not_ready")
    assert open_alert(f"route_configuration:{route.pk}")


@pytest.mark.django_db
def test_invalid_stored_profile_is_not_ready(routed):
    """A stored profile that no longer validates answers 503 instead of accepting requests."""
    from primero.services.routes import checked_profile

    routed.envelope_profile = {"name": "custom"}
    with pytest.raises(ApiError) as refused:
        checked_profile(routed)
    assert refused.value.status_code == 503
    assert open_alert(f"route_configuration:{routed.pk}")


@pytest.mark.django_db
def test_choose_route_refuses_an_explicit_route_without_source_routing(routed):
    """A route code from a source without routing is refused; without one the default service applies."""
    from primero.services.routes import choose_route

    source = routed.source
    source.routing_enabled = False
    with pytest.raises(ApiError) as refused:
        choose_route(source, {"route_code": routed.code, "service_code": "x"})
    assert (refused.value.status_code, refused.value.error_code) == (422, "service_inactive")
    assert refused.value.fields == [{"path": "referral.route_code", "code": "inactive"}]
    assert choose_route(source, {"service_code": routed.code}) is None
    source.routing_enabled = True
    assert choose_route(source, {"service_code": routed.code}).pk == routed.pk
    with pytest.raises(ApiError):
        choose_route(source, {"service_code": "unknown-route"})


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change",
    [
        {"enabled": False},
        {"approved_by": ""},
        {"data_sharing_reference": ""},
        {"operation_types": [OperationType.SEND_UPDATE]},
    ],
)
def test_require_route_refuses_a_route_not_approved_for_the_operation(routed, change):
    """Disabled, unapproved, unreferenced or wrong-operation routes are 422 service_inactive."""
    from primero.services.routes import require_route

    for key, value in change.items():
        setattr(routed, key, value)
    with pytest.raises(ApiError) as refused:
        require_route(routed, OperationType.CREATE_REFERRAL)
    assert (refused.value.status_code, refused.value.error_code) == (422, "service_inactive")


@pytest.mark.django_db
def test_require_route_locked_refuses_a_route_changed_since_it_was_read(routed):
    """Under the lock, a destination connection or profile changed since the read answers 503 not_ready."""
    from primero.services.routes import require_route

    assert require_route(routed, OperationType.CREATE_REFERRAL, locked=True).pk == routed.pk
    stale = Route.objects.select_related("destination").get(pk=routed.pk)
    Destination.objects.filter(pk=routed.destination_id).update(
        connection={**routed.destination.connection, "create_path": "/moved"}
    )
    with pytest.raises(ApiError) as refused:
        require_route(stale, OperationType.CREATE_REFERRAL, locked=True)
    assert refused.value.status_code == 503
    stale = Route.objects.select_related("destination").get(pk=routed.pk)
    Route.objects.filter(pk=routed.pk).update(envelope_profile={"name": "generic"})
    with pytest.raises(ApiError) as refused:
        require_route(stale, OperationType.CREATE_REFERRAL, locked=True)
    assert refused.value.status_code == 503


@pytest.mark.django_db
def test_route_mapping_without_an_active_mapping_is_not_ready(routed, settings):
    """A route without an active mapping answers 503 with an alert, cleared once a mapping is active."""
    from primero.mapping import activation
    from primero.services.routes import route_mapping

    key = f"route_mapping:{routed.pk}"
    with pytest.raises(ApiError) as refused:
        route_mapping(routed)
    assert refused.value.status_code == 503
    assert open_alert(key)
    activation.activate(settings.PRIMERO["MAPPING_FILE"], by="synthetic", route_id=routed.pk)
    assert route_mapping(routed).version
    assert not open_alert(key)


@pytest.mark.django_db
def test_route_connector_needs_a_ready_destination(routed, settings, monkeypatch):
    """A REST destination missing its credential answers 503 and alerts; a ready one gets a REST connector."""
    from primero.services.routes import route_connector

    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("destination.test", "SYNTHETIC_REST_TOKEN")})
    monkeypatch.delenv("SYNTHETIC_REST_TOKEN", raising=False)
    destination = routed.destination
    destination.connection = {**destination.connection, "auth_mode": "bearer", "secret_env": "SYNTHETIC_REST_TOKEN"}
    destination.save(update_fields=["connection"])
    with pytest.raises(ApiError) as refused:
        route_connector(routed)
    assert refused.value.status_code == 503
    assert Alert.objects.filter(kind="destination_configuration", resolved_at__isnull=True).exists()
    monkeypatch.setenv("SYNTHETIC_REST_TOKEN", "synthetic-local-value")
    connector = route_connector(routed)
    assert type(connector).__name__ == "RestConnector"
    assert not Alert.objects.filter(kind="destination_configuration", resolved_at__isnull=True).exists()


# -- connection configuration ----------------------------------------------------------------


def _with(data, **changes):
    return {**data, **changes}


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: {k: v for k, v in d.items() if k != "name"}, "Supply code, name"),
        (lambda d: _with(d, code="Bad Code"), "new destination code"),
        (lambda d: _with(d, code="primero-lesotho"), "new destination code"),
        (lambda d: _with(d, name=" padded"), "new destination code"),
        (lambda d: _with(d, connector_type="soap"), "supported connector"),
        (lambda d: _with(d, connector_type=["rest"]), "supported connector"),
        (lambda d: _with(d, environment="another-environment"), "supported connector"),
        (lambda d: _with(d, enabled="yes"), "true or false"),
        (lambda d: _with(d, connection={**d["connection"], "bogus": 1}), "Unsupported destination connection field"),
        (lambda d: _with(d, connection="https://destination.test"), "Unsupported destination connection field"),
        (lambda d: _with(d, connection={**d["connection"], "request_schema": {"bogus": {}}}), "REST request schema"),
        (lambda d: _with(d, connection={**d["connection"], "read_timeout": "slow"}), "Invalid destination connection"),
        (lambda d: _with(d, connection={**d["connection"], "base_url": "https://other.test"}), "approved list"),
    ],
)
def test_destination_proposal_refusals(settings, rest_policy, mutate, message):
    """A destination proposal with missing, mis-typed or unsafe values is refused with a fixed message."""
    with pytest.raises(ValidationError, match=message):
        destination_values(mutate(proposal(settings)))


def test_destination_timeouts_must_fit_in_one_lease(settings, rest_policy):
    """Connect plus read timeout at or over the worker lease is refused."""
    settings.PRIMERO = {**settings.PRIMERO, "LEASE_SECONDS": 20}
    with pytest.raises(ValidationError, match="Invalid destination connection"):
        destination_values(proposal(settings))
    settings.PRIMERO = {**settings.PRIMERO, "LEASE_SECONDS": 21}
    assert destination_values(proposal(settings))["code"] == "rest-test"


@pytest.fixture
def route_proposal(routed):
    return {
        "source": routed.source.name,
        "code": "second-route",
        "destination": routed.destination_id,
        "enabled": True,
        "operation_types": [OperationType.CREATE_REFERRAL, OperationType.CREATE_REFERRAL],
        "data_sharing_reference": "Synthetic agreement",
    }


@pytest.mark.django_db
def test_route_proposal_is_resolved_and_deduplicated(route_proposal, routed):
    """A valid route proposal resolves its source and destination and lists each operation type once."""
    values = route_values(route_proposal)
    assert values["source"] == routed.source and values["destination"] == routed.destination
    assert values["operation_types"] == [OperationType.CREATE_REFERRAL]
    assert values["envelope_profile"] == {}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"extra": 1}, "Supply source, code"),
        ({"code": ""}, "Invalid source, route code"),
        ({"destination": "Not A Slug"}, "Invalid source, route code"),
        ({"enabled": 1}, "true or false"),
        ({"operation_types": []}, "create referral or send update"),
        ({"operation_types": ["delete"]}, "create referral or send update"),
        ({"data_sharing_reference": ""}, "data-sharing approval reference"),
        ({"source": "unknown-source"}, "active source and a configured"),
        ({"destination": "missing-destination"}, "active source and a configured"),
        ({"destination": "primero-lesotho"}, "active source and a configured"),
        ({"envelope_profile": {"name": "custom"}}, "OPENCHS or generic"),
        ({"operation_types": [OperationType.SEND_UPDATE]}, "update path"),
    ],
)
def test_route_proposal_refusals(route_proposal, changes, message):
    """Route proposals with bad shapes, unknown parties, invalid profiles or unsupported updates are refused."""
    from primero.services.routes import legacy_route

    legacy_route(ClientCredential.objects.get(name="routed"), "legacy-code")  # the legacy destination exists
    with pytest.raises(ValidationError, match=message):
        route_values({**route_proposal, **changes})


@pytest.mark.django_db
def test_enabled_route_needs_an_enabled_destination(route_proposal, routed):
    """An enabled route cannot point at a disabled destination; a disabled route may."""
    Destination.objects.filter(pk=routed.destination_id).update(enabled=False)
    with pytest.raises(ValidationError, match="enabled destination"):
        route_values(route_proposal)
    assert route_values({**route_proposal, "enabled": False})["enabled"] is False


@pytest.mark.django_db
def test_primero_route_proposal_must_require_consent(settings, routed, route_proposal):
    """A route to a Primero destination cannot waive consent."""
    Destination.objects.create(
        code="primero-configured",
        name="Configured Primero",
        connector_type="primero",
        enabled=True,
        environment=settings.PRIMERO["ENVIRONMENT"],
    )
    proposal_ = {
        **route_proposal,
        "destination": "primero-configured",
        "envelope_profile": {"name": "generic", "consent": "not_applicable"},
    }
    with pytest.raises(ValidationError, match="require consent"):
        route_values(proposal_)


@pytest.fixture
def reference_proposal(reference_policy):
    source, _ = add_source("ref-proposer")
    return {
        "source": source.name,
        "name": "categories",
        "base_url": "https://reference.test",
        "root": "1",
        "refresh_minutes": 60,
        "enabled": True,
        "connection": {"secret_env": TOKEN_ENV},
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"surprise": 1}, "Supply source, name"),
        ({"name": "bad name"}, "reference set name"),
        ({"name": "categorías"}, "reference set name"),
        ({"enabled": "true"}, "reference set name"),
        ({"source": "unknown-source"}, "active source"),
        ({"roots": ["1", "2"]}, "root or roots"),
        ({"refresh_minutes": 5}, "60 to 10080"),
    ],
)
def test_reference_proposal_refusals(reference_proposal, changes, message):
    """Reference proposals with bad shapes, names, sources, roots or schedules are refused."""
    with pytest.raises(ValidationError, match=message):
        reference_values({**reference_proposal, **changes})


@pytest.mark.django_db
def test_enabled_reference_proposal_needs_its_credential(reference_proposal, monkeypatch):
    """An enabled reference connection needs its credential variable set; a disabled one does not."""
    monkeypatch.delenv(TOKEN_ENV)
    with pytest.raises(ValidationError, match="environment variables"):
        reference_values(reference_proposal)
    values = reference_values({**reference_proposal, "enabled": False})
    assert (values["roots"], values["secret_env"], values["reference_format"]) == (["1"], TOKEN_ENV, "openchs")


def test_inline_credentials_are_found_anywhere_in_a_proposal(settings, monkeypatch):
    """A bound credential value is refused in nested keys, values and lists, and inside longer strings."""
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("x.test", "SYNTH_LONG"), ("x.test", "SYNTH_SHORT")})
    monkeypatch.setenv("SYNTH_LONG", "synthetic-long-value")
    monkeypatch.setenv("SYNTH_SHORT", "abc")
    for data in (
        {"connection": {"headers": ["x", "synthetic-long-value"]}},
        {"synthetic-long-value": 1},
        {"note": "prefix synthetic-long-value suffix"},
        {"list": [[{"deep": "abc"}]]},
    ):
        with pytest.raises(ValidationError, match="environment variable names"):
            reject_inline_credentials(data)
    reject_inline_credentials({"note": "abcdef", "count": 3})  # a short secret only matches exactly


def test_inline_credentials_check_is_a_no_op_without_bound_values(settings, monkeypatch):
    """With no bound variables set, nothing is refused."""
    settings.GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS = frozenset({("x.test", "SYNTH_UNSET")})
    monkeypatch.delenv("SYNTH_UNSET", raising=False)
    reject_inline_credentials({"anything": "synthetic"})


@pytest.mark.django_db
def test_prepare_refuses_an_unknown_kind(admin_user):
    """A change of an unknown kind is refused."""
    with pytest.raises(ValidationError, match="Unknown connection change type"):
        prepare(ConfigChange(kind="webhook", proposed={}, created_by=admin_user))


def _proposed(kind, data, user):
    change = ConfigChange(kind=kind, proposed=data, created_by=user)
    prepare(change)
    change.save()
    return change


@pytest.mark.django_db
def test_approve_needs_the_permission(settings, rest_policy, admin_user, django_user_model):
    """Only a user with approve_configchange may approve."""
    change = _proposed("destination", proposal(settings), admin_user)
    clerk = django_user_model.objects.create_user(username="clerk", is_staff=True)
    with pytest.raises(PermissionDenied):
        approve(change.pk, clerk)
    clerk.user_permissions.add(Permission.objects.get(codename="approve_configchange"))
    clerk = django_user_model.objects.get(pk=clerk.pk)
    assert approve(change.pk, clerk).approved_by == clerk


@pytest.mark.django_db
def test_approving_twice_applies_and_audits_once(settings, rest_policy, admin_user):
    """A second approval returns the change as it is, without another audit event."""
    change = _proposed("destination", proposal(settings), admin_user)
    first = approve(change.pk, admin_user)
    second = approve(change.pk, admin_user)
    assert first.approved_at == second.approved_at
    assert AuditEvent.objects.filter(event_type="connection_config").count() == 1


@pytest.mark.django_db
def test_approve_refuses_when_the_live_configuration_moved(settings, rest_policy, admin_user):
    """A proposal based on an older live configuration must be submitted again."""
    data = proposal(settings)
    Destination.objects.create(**data)
    change = _proposed("destination", {**data, "name": "Renamed"}, admin_user)
    Destination.objects.filter(pk=data["code"]).update(name="Changed meanwhile")
    with pytest.raises(ValidationError, match="live configuration changed"):
        approve(change.pk, admin_user)


@pytest.mark.django_db
def test_approve_refuses_a_connection_change_while_operations_are_queued(settings, routed, admin_user):
    """A destination's connection cannot change while it still has undelivered operations."""
    import uuid

    from primero.models import Operation, Referral

    destination = routed.destination
    referral = Referral.objects.create(
        referral_ref="LSR-SYNTHETIC-1",
        client=routed.source,
        destination=destination,
        route=routed,
        openchs_case_id="C-synthetic",
        openchs_referral_id="R-synthetic",
        service_code=routed.code,
        primero_case_uuid=uuid.uuid4(),
        created_by="synthetic",
        consent_status="given",
    )
    Operation.objects.create(
        client=routed.source,
        referral=referral,
        type=OperationType.CREATE_REFERRAL,
        step="send",
        destination=destination,
        route=routed,
        idempotency_key="synthetic-queued",
        request_fingerprint="synthetic",
        initiated_by="synthetic",
        mapping_version="synthetic",
        mapping_hash="synthetic",
    )
    data = proposal(settings)
    data["connection"] = {**data["connection"], "create_path": "/v2/records"}
    change = _proposed("destination", data, admin_user)
    with pytest.raises(ValidationError, match="queued operations"):
        approve(change.pk, admin_user)
    assert Destination.objects.get(pk=destination.pk).connection["create_path"] == "/records"


@pytest.mark.django_db
def test_approve_refuses_moving_a_route_to_another_destination(settings, routed, admin_user):
    """An existing route keeps its destination; moving it needs a new route code."""
    other = Destination.objects.create(**{**proposal(settings), "code": "rest-other", "name": "Other REST"})
    data = {
        "source": routed.source.name,
        "code": routed.code,
        "destination": other.pk,
        "enabled": True,
        "operation_types": [OperationType.CREATE_REFERRAL],
        "data_sharing_reference": "Synthetic",
    }
    change = _proposed("route", data, admin_user)
    with pytest.raises(ValidationError, match="new route code"):
        approve(change.pk, admin_user)
    assert Route.objects.get(pk=routed.pk).destination_id == routed.destination_id


@pytest.mark.django_db
def test_approving_a_disabled_reference_connection_resolves_its_alerts(reference_proposal, admin_user):
    """Approving a reference connection as disabled stores it and resolves its drift and configuration alerts."""
    from primero.alerts import raise_alert

    enabled = _proposed("reference", reference_proposal, admin_user)
    approve(enabled.pk, admin_user)
    connection = ReferenceConnection.objects.get()
    assert connection.enabled
    raise_alert("reference_drift", f"reference_drift:{connection.pk}")
    raise_alert("reference_configuration", f"reference_configuration:{connection.pk}")
    disabled = _proposed("reference", {**reference_proposal, "enabled": False}, admin_user)
    approve(disabled.pk, admin_user)
    connection.refresh_from_db()
    assert connection.enabled is False
    assert not Alert.objects.filter(resolved_at__isnull=True).exists()
    reasons = list(
        AuditEvent.objects.filter(event_type="connection_config").values_list("data__reason_code", flat=True)
    )
    assert reasons == ["reference_approved", "reference_approved"]
