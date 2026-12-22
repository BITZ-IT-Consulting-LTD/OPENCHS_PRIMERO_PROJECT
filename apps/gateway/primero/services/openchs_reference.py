"""Fetch only the configured source's category tree. Locations use the same OPENCHS tree API."""

import json
import re
import time
from collections import deque
from dataclasses import fields
from urllib.parse import urlencode, urlsplit

import requests
from django.conf import settings
from django.db import transaction
from django.db.models import Q

from primero.alerts import raise_alert, resolve_alert
from primero.callbacks.transport import UnsafeTarget
from primero.connectors import errors
from primero.connectors.auth import (
    REFERENCE_MODES,
    OutboundAuth,
    OutboundAuthConfig,
    bearer_headers,
    missing_env,
    token_response,
)
from primero.connectors.endpoint_policy import (
    configure_session,
    validate_origin,
)
from primero.mapping import activation
from primero.mapping.config import MappingConfigError
from primero.mapping.hierarchy import coverage
from primero.models import GatewayState, ReferenceConnection, Route

from .reference_json import fetch_json_tree, tree_options
from .reference_sets import LIMIT, MAX_ROWS, ReferenceError, save_version, validate_rows


def reference_auth(base, data, *, resolve=False):
    """Validate a reference endpoint and its read-only credential; bearer is the default mode.

    Refuses unknown authentication fields and any endpoint or credential binding the outbound policy rejects.
    Returns the checked base URL and the authentication configuration.
    """
    if not isinstance(data, dict) or data.keys() - {item.name for item in fields(OutboundAuthConfig)}:
        raise ReferenceError("Unsupported reference authentication field.")
    try:
        base = validate_origin(base, resolve=resolve)
        config = OutboundAuthConfig(**{"auth_mode": "bearer", **data})
        config.validate_auth(base, REFERENCE_MODES, resolve=resolve)
    except (UnsafeTarget, ValueError, TypeError):
        raise ReferenceError(
            "Configure an allowed HTTPS endpoint and bind its read-only credential to that host."
        ) from None
    return base, config


def reference_settings(base, root, secret_env, minutes):
    """Validate a root, refresh interval and secret variable for a reference endpoint; returns the base URL."""
    validate_schedule(root, minutes)
    return reference_auth(base, {"secret_env": secret_env}, resolve=True)[0]


def validate_schedule(root, minutes, reference_format="openchs", fetch_config=None):
    """Check a root and a refresh interval of 60 to 10080 minutes, for an OPENCHS numeric root or a JSON tree."""
    if not isinstance(root, str) or len(root) > 32 or type(minutes) is not int or not 60 <= minutes <= 10080:
        raise ReferenceError("Provide a valid root and an interval of 60 to 10080 minutes.")
    if reference_format == "json_tree":
        tree_options(fetch_config, root)
    elif reference_format != "openchs" or fetch_config or not re.fullmatch(r"[0-9]{1,32}", root):
        raise ReferenceError("Choose the OPENCHS numeric root or a configured JSON tree.")


def validate_roots(roots, minutes, reference_format, fetch_config):
    """Check 1 to 20 distinct roots (exactly one for a JSON tree), each against the schedule rules."""
    if (
        not isinstance(roots, list)
        or not 1 <= len(roots) <= 20
        or not all(isinstance(root, str) for root in roots)
        or len(set(roots)) != len(roots)
        or (reference_format == "json_tree" and len(roots) != 1)
    ):
        raise ReferenceError("Choose distinct approved roots. JSON tree requires one root.")
    for root in roots:
        validate_schedule(root, minutes, reference_format, fetch_config)


def configured_reference(connection):
    """The checked base URL and authentication configuration of a stored reference connection."""
    return reference_auth(connection.base_url, {"secret_env": connection.secret_env, **connection.auth_config})


def fetch_tree(source_id, root, *, configured=None):
    """Fetch a source's reference tree through its configured connection, or the legacy OPENCHS settings.

    A configured connection must belong to the source and be enabled. The legacy path takes a numeric root
    only, and its settings must name this source.
    """
    if configured is not None:
        if configured.source_id != source_id or not configured.enabled:
            raise ReferenceError("Choose the source's reference connection.")
        return _read_configured(configured, root)
    if not isinstance(root, str) or not re.fullmatch(r"[0-9]{1,32}", root):
        raise ReferenceError("Invalid reference root.")
    base, token = _legacy_connection(source_id)
    return _read_tree(base, root, token=token)


def _read_configured(connection, root, *, root_only=False):
    base, config = configured_reference(connection)
    roots = connection.roots or [root]
    validate_roots(roots, connection.refresh_minutes, connection.reference_format, connection.fetch_config)
    if missing_env(config.auth_env_names()):
        raise ReferenceError("Set the read-only reference credential.")
    json_tree = connection.fetch_config if connection.reference_format == "json_tree" else None
    return _read_tree(base, root, config=config, root_only=root_only, json_tree=json_tree, roots=roots)


def _legacy_connection(source_id):
    connection = settings.OPENCHS_REFERENCE
    base = connection["base_url"].rstrip("/")
    url = urlsplit(base)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
        or not connection["token"]
        or connection["source_id"] != str(source_id)
    ):
        raise ReferenceError("Configure this source's HTTPS reference connection and read-only credential.")
    return base, connection["token"]


# One refresh may make many requests; the whole crawl gets one wall-clock budget so a slow or trickling
# source cannot hold the scheduler loop (and the alert and audit jobs behind it) for hours.
REFRESH_BUDGET_SECONDS = 300


def _read_tree(base, root, *, token=None, config=None, root_only=False, json_tree=None, roots=None):
    seed = set(roots or [root])
    pending = deque(roots or [root])
    seen = set(seed)
    rows = []
    total_bytes = 0
    deadline = time.monotonic() + REFRESH_BUDGET_SECONDS
    try:
        with requests.Session() as session:
            session.trust_env = False
            auth = None
            if config is not None:
                configure_session(session)
                auth = OutboundAuth(
                    config, lambda url, **kwargs: token_response(session, url, timeout=(5, 15), verify=True, **kwargs)
                )
            else:
                session.headers.update(bearer_headers(token))

            def read(url):
                nonlocal total_bytes
                blob, total_bytes = _read_category(session, url, auth, total_bytes, deadline=deadline)
                return json.loads(blob)

            if json_tree is not None:
                return fetch_json_tree(base, root, json_tree, read, root_only=root_only)

            while pending:
                parent = pending.popleft()
                data = read(f"{base}/categories/{parent}")
                children = data.get("subcategories") if isinstance(data, dict) else None
                if not isinstance(children, list):
                    raise ReferenceError("Invalid reference response.")
                children = _remaining_children(read, base, parent, data, list(children))
                if parent in seed:
                    roots = [
                        x
                        for x in data.get("categories", []) or []
                        if isinstance(x, list) and len(x) > 6 and str(x[0]) == parent
                    ]
                    if len(roots) != 1:
                        raise ReferenceError("The service did not identify the requested root.")
                    rows.append({"code": parent, "label": roots[0][5], "parent_code": ""})
                for child in children:
                    if not isinstance(child, list) or len(child) < 9:
                        raise ReferenceError("Invalid reference row.")
                    code = str(child[0])
                    if (
                        not re.fullmatch(r"[0-9]{1,32}", code)
                        or str(child[8]) != parent
                        or code in seen
                        or len(seen) >= MAX_ROWS
                    ):
                        raise ReferenceError("Invalid, duplicate or excessive reference rows.")
                    rows.append({"code": code, "label": child[5], "parent_code": parent})
                    seen.add(code)
                    if not root_only:
                        pending.append(code)
    except ReferenceError:
        raise
    except (requests.RequestException, errors.ConnectorError, UnsafeTarget, ValueError, RecursionError):
        raise ReferenceError("Could not read the reference tree.") from None
    return validate_rows(rows)


# OPENCHS returns the first page of children with categories/<id> and states the total in
# subcategories_ctx as [offset, limit, from, to, total]. Later pages come from subcategories/.
CHILD_PAGE = 100


def _declared_total(data):
    ctx = data.get("subcategories_ctx")
    row = ctx[0] if isinstance(ctx, list) and ctx and isinstance(ctx[0], list) else None
    if row is None or len(row) < 5 or not re.fullmatch(r"[0-9]{1,9}", str(row[4])):
        return None
    total = int(row[4])
    if total > MAX_ROWS:
        raise ReferenceError("Invalid, duplicate or excessive reference rows.")
    return total


def _remaining_children(read, base, parent, data, children):
    total = _declared_total(data)
    while total is not None and len(children) < total:
        query = urlencode({"category_id_": parent, "_o": len(children), "_c": CHILD_PAGE})
        page = read(f"{base}/subcategories/?{query}")
        more = page.get("subcategories") if isinstance(page, dict) else None
        if not isinstance(more, list) or not more:
            raise ReferenceError("The reference service returned fewer child rows than it declared.")
        children.extend(more)
    if total is not None and len(children) != total:
        raise ReferenceError("The reference service returned more child rows than it declared.")
    return children


def _read_category(session, url, auth, total_bytes, *, deadline=None):
    retried = False
    while True:
        if deadline is not None and time.monotonic() > deadline:
            raise ReferenceError("Reference refresh exceeded its time budget.")
        headers, basic = auth.request() if auth else ({}, None)
        with session.get(
            url,
            allow_redirects=False,
            timeout=(5, 15),
            stream=True,
            **({"headers": headers, "auth": basic} if auth else {}),
        ) as response:
            if response.status_code == 401 and auth and auth.refresh_after_401(retried):
                retried = True
                continue
            if response.status_code != 200:
                raise ReferenceError(f"Reference service returned HTTP {response.status_code}.")
            blob = bytearray()
            for chunk in response.iter_content(16384):
                if deadline is not None and time.monotonic() > deadline:
                    raise ReferenceError("Reference refresh exceeded its time budget.")
                total_bytes += len(chunk)
                if total_bytes > LIMIT * 10 or len(blob) + len(chunk) > LIMIT:
                    raise ReferenceError("Reference response is too large.")
                blob.extend(chunk)
            return blob, total_bytes


def test_reference_connection(connection):
    """Read the connection's roots without descending into children, to prove access; nothing is stored."""
    _read_configured(connection, connection.root, root_only=True)


def refresh(connection):
    """Fetch a connection's tree and store it as a new reference set version, or reuse an identical one.

    A failed fetch raises a `reference_configuration` alert. The result is discarded if the connection was
    edited or disabled, or its source revoked, during the fetch. Codes that an active mapping still uses but
    the source no longer lists raise a `reference_drift` alert. Returns a one-line summary.
    """
    configuration_alert = f"reference_configuration:{connection.pk}"
    try:
        rows = fetch_tree(connection.source_id, connection.root, configured=connection)
    except ReferenceError:
        raise_alert("reference_configuration", configuration_alert)
        raise
    resolve_alert(configuration_alert)
    with transaction.atomic():
        # Ignore a response for a connection edited or disabled while the fetch was in flight.
        current = (
            ReferenceConnection.objects.select_for_update()
            .filter(
                pk=connection.pk,
                source_id=connection.source_id,
                enabled=True,
                source__is_active=True,
                source__revoked_at__isnull=True,
                base_url=connection.base_url,
                root=connection.root,
                roots=connection.roots,
                secret_env=connection.secret_env,
                auth_config=connection.auth_config,
                reference_format=connection.reference_format,
                fetch_config=connection.fetch_config,
                name=connection.name,
            )
            .first()
        )
        if current is None:
            return "configuration changed"
        version = save_version(current.source_id, current.name, rows, "fetched")
        current.latest = version
        current.save(update_fields=["latest"])
        removed = _mapped_removed_codes(current, {row["code"] for row in rows})
        alert_key = f"reference_drift:{current.pk}"
        if removed:
            raise_alert("reference_drift", alert_key)
        else:
            resolve_alert(alert_key)
    return f"version {version.version}, {len(rows)} codes, {len(removed)} mapped codes removed"


def _mapped_removed_codes(connection, available):
    identifiers = Route.objects.filter(source_id=connection.source_id, legacy=False, enabled=True).values_list(
        "pk", flat=True
    )
    keys = [f"{activation.ACTIVE_KEY}@{pk}" for pk in identifiers]
    pointers = GatewayState.objects.filter(Q(key=activation.ACTIVE_KEY) | Q(key__in=keys)).values_list(
        "value", flat=True
    )
    removed = set()
    for digest in {pointer.get("hash") for pointer in pointers} - {None, ""}:
        try:
            mapping = activation.load_snapshot(digest)
        except MappingConfigError:
            continue
        for table, attached in mapping.reference_trees.items():
            if any(tree["source"] == connection.source.name and tree["name"] == connection.name for tree in attached):
                removed.update(
                    row["code"]
                    for row in coverage(mapping, table)
                    if row["target"] is not None
                    and row["code"] not in available
                    and row["tree_source"] == connection.source.name
                    and row["tree_name"] == connection.name
                )
    return removed
