"""Fetch only the configured source's category tree. Locations use the same OPENCHS tree API."""

import json
import re
from collections import deque
from dataclasses import fields
from urllib.parse import urlsplit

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
    validate_schedule(root, minutes)
    return reference_auth(base, {"secret_env": secret_env}, resolve=True)[0]


def validate_schedule(root, minutes, reference_format="openchs", fetch_config=None):
    if not isinstance(root, str) or len(root) > 32 or type(minutes) is not int or not 60 <= minutes <= 10080:
        raise ReferenceError("Provide a valid root and an interval of 60 to 10080 minutes.")
    if reference_format == "json_tree":
        tree_options(fetch_config, root)
    elif reference_format != "openchs" or fetch_config or not re.fullmatch(r"[0-9]{1,32}", root):
        raise ReferenceError("Choose the OPENCHS numeric root or a configured JSON tree.")


def configured_reference(connection):
    return reference_auth(connection.base_url, {"secret_env": connection.secret_env, **connection.auth_config})


def fetch_tree(source_id, root, *, configured=None):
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
    validate_schedule(root, connection.refresh_minutes, connection.reference_format, connection.fetch_config)
    if missing_env(config.auth_env_names()):
        raise ReferenceError("Set the read-only reference credential.")
    json_tree = connection.fetch_config if connection.reference_format == "json_tree" else None
    return _read_tree(base, root, config=config, root_only=root_only, json_tree=json_tree)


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


def _read_tree(base, root, *, token=None, config=None, root_only=False, json_tree=None):
    pending = deque([root])
    seen = {root}
    rows = []
    total_bytes = 0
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
                blob, total_bytes = _read_category(session, url, auth, total_bytes)
                return json.loads(blob)

            if json_tree is not None:
                return fetch_json_tree(base, root, json_tree, read, root_only=root_only)

            while pending:
                parent = pending.popleft()
                data = read(f"{base}/categories/{parent}")
                children = data.get("subcategories") if isinstance(data, dict) else None
                if not isinstance(children, list):
                    raise ReferenceError("Invalid reference response.")
                if parent == root:
                    roots = [
                        x
                        for x in data.get("categories", []) or []
                        if isinstance(x, list) and len(x) > 6 and str(x[0]) == root
                    ]
                    if len(roots) != 1:
                        raise ReferenceError("The service did not identify the requested root.")
                    rows.append(dict(code=root, label=roots[0][5], parent_code=""))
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
                    rows.append(dict(code=code, label=child[5], parent_code=parent))
                    seen.add(code)
                    if not root_only:
                        pending.append(code)
    except ReferenceError:
        raise
    except (requests.RequestException, errors.ConnectorError, UnsafeTarget, ValueError, RecursionError):
        raise ReferenceError("Could not read the reference tree.") from None
    return validate_rows(rows)


def _read_category(session, url, auth, total_bytes):
    retried = False
    while True:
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
                total_bytes += len(chunk)
                if total_bytes > LIMIT * 10 or len(blob) + len(chunk) > LIMIT:
                    raise ReferenceError("Reference response is too large.")
                blob.extend(chunk)
            return blob, total_bytes


def test_reference_connection(connection):
    _read_configured(connection, connection.root, root_only=True)


def refresh(connection):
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
        for table, tree in mapping.reference_trees.items():
            if tree["source"] == connection.source.name and tree["name"] == connection.name:
                removed.update(
                    row["code"]
                    for row in coverage(mapping, table)
                    if row["target"] is not None and row["code"] not in available
                )
    return removed
