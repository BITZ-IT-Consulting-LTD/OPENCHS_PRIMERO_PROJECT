"""Fetch only the configured source's category tree. Locations use the same OPENCHS tree API."""

import json
import re
from collections import deque
from urllib.parse import urlsplit

import requests
from django.conf import settings

from .reference_sets import LIMIT, MAX_ROWS, ReferenceError, validate_rows


def fetch_tree(source_id, root):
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
    if not re.fullmatch(r"[0-9]{1,32}", root):
        raise ReferenceError("Invalid reference root.")
    pending = deque([root])
    seen = {root}
    rows = []
    total_bytes = 0
    try:
        with requests.Session() as session:
            session.trust_env = False
            session.headers["Authorization"] = "Bearer " + connection["token"]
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
                        for x in data.get("categories", [])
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
    except (requests.RequestException, UnicodeError, json.JSONDecodeError):
        raise ReferenceError("Could not read the reference tree.") from None
    return validate_rows(rows)
