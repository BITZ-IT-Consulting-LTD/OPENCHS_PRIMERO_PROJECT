"""Fetch only the configured source's category tree. Locations use the same OPENCHS tree API."""

import json
import os
import re
from collections import deque
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.db import transaction
from django.db.models import Q

from primero.alerts import raise_alert, resolve_alert
from primero.callbacks.transport import UnsafeTarget
from primero.connectors.endpoint_policy import (
    ENV_NAME,
    configure_session,
    validate_credential_bindings,
    validate_origin,
)
from primero.mapping import activation
from primero.mapping.config import MappingConfigError
from primero.mapping.hierarchy import coverage
from primero.models import GatewayState, ReferenceConnection, Route

from .reference_sets import LIMIT, MAX_ROWS, ReferenceError, save_version, validate_rows


def reference_settings(base, root, secret_env, minutes):
    if not (re.fullmatch(r"[0-9]{1,32}", root) and ENV_NAME.fullmatch(secret_env) and 60 <= minutes <= 10080):
        raise ReferenceError(
            "Provide a numeric root, an environment variable name and an interval of 60 to 10080 minutes."
        )
    try:
        base = validate_origin(base, resolve=True)
        validate_credential_bindings(base, secret_env)
        return base
    except (UnsafeTarget, ValueError):
        raise ReferenceError(
            "Configure an allowed HTTPS endpoint and bind its read-only credential to that host."
        ) from None


def fetch_tree(source_id, root, *, configured=None):
    base, token = _connection(source_id, configured)
    if not re.fullmatch(r"[0-9]{1,32}", root):
        raise ReferenceError("Invalid reference root.")
    return _read_tree(base, root, token, pinned=configured is not None)


def _connection(source_id, configured):
    if configured is not None:
        if configured.source_id != source_id or not configured.enabled or not ENV_NAME.fullmatch(configured.secret_env):
            raise ReferenceError("Choose the source's reference connection.")
        try:
            base = validate_origin(configured.base_url)
            validate_credential_bindings(base, configured.secret_env)
        except (UnsafeTarget, ValueError):
            raise ReferenceError(
                "Configure an allowed HTTPS endpoint and bind its read-only credential to that host."
            ) from None
        token = os.environ.get(configured.secret_env)
        if not token:
            raise ReferenceError("Set the read-only reference credential.")
        return base, token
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


def _read_tree(base, root, token, *, pinned):
    pending = deque([root])
    seen = {root}
    rows = []
    total_bytes = 0
    try:
        with requests.Session() as session:
            session.trust_env = False
            if pinned:
                configure_session(session)
            session.headers["Authorization"] = "Bearer " + token
            while pending:
                parent = pending.popleft()
                with session.get(
                    f"{base}/categories/{parent}", allow_redirects=False, timeout=(5, 15), stream=True
                ) as r:
                    if r.status_code != 200:
                        raise ReferenceError(f"Reference service returned HTTP {r.status_code}.")
                    blob = bytearray()
                    for chunk in r.iter_content(16384):
                        total_bytes += len(chunk)
                        if total_bytes > LIMIT * 10 or len(blob) + len(chunk) > LIMIT:
                            raise ReferenceError("Reference response is too large.")
                        blob.extend(chunk)
                data = json.loads(blob)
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
                    pending.append(code)
    except (requests.RequestException, UnsafeTarget, UnicodeError, json.JSONDecodeError, RecursionError):
        raise ReferenceError("Could not read the reference tree.") from None
    return validate_rows(rows)


def refresh(connection):
    rows = fetch_tree(connection.source_id, connection.root, configured=connection)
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
