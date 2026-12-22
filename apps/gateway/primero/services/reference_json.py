"""Read approved JSON vocabulary collections with bounded traversal."""

import re
from collections import deque
from urllib.parse import urlencode, urljoin, urlsplit

from primero.connectors.endpoint_policy import checked_path
from primero.connectors.json_paths import lookup, valid_path

from .reference_sets import MAX_ROWS, ReferenceError, validate_rows

CODE_IN_PATH = re.compile(r"[A-Za-z0-9_-]{1,128}")
OPTIONS = {"path", "children_path", "items", "code", "label", "parent", "next_link", "page_parameter", "page_cap"}
DEFAULTS = {
    "children_path": "",
    "items": "",
    "code": "code",
    "label": "label",
    "parent": "parent_code",
    "next_link": "",
    "page_parameter": "",
    "page_cap": 20,
}


def tree_options(data, root):
    """Validate JSON tree options for a reference import and fill in the defaults.

    Paths must be local templates (`{root}`, and `{parent}` in the child path), field selectors valid JSON
    paths, and pagination either a page parameter or a next link, never both, with a page cap of 1 to 100.
    """
    if not isinstance(data, dict) or data.keys() - OPTIONS or "path" not in data:
        raise ReferenceError("Configure the JSON tree path and supported field selectors.")
    values = {**DEFAULTS, **data}
    if not all(isinstance(values[k], str) for k in OPTIONS - {"page_cap"}):
        raise ReferenceError("Use text for paths, field selectors and the page parameter.")
    path, children = values["path"], values["children_path"]
    try:
        checked_path(path.replace("{root}", "root"), allow_remote_id=False)
        if children:
            if "{parent}" not in children:
                raise ValueError
            checked_path(children.replace("{root}", "root").replace("{parent}", "parent"), allow_remote_id=False)
    except ValueError:
        raise ReferenceError("Use local path templates with root and parent placeholders.") from None
    if "{root}" in (path + children) and not CODE_IN_PATH.fullmatch(root):
        raise ReferenceError("The configured root is invalid for a path.")
    for name in ("code", "label", "parent", "items", "next_link"):
        if not valid_path(values[name], allow_empty=name in {"items", "parent", "next_link"}):
            raise ReferenceError("Choose valid JSON field paths or array indexes.")
    parameter, limit = values["page_parameter"], values["page_cap"]
    if (
        (parameter and (values["next_link"] or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,47}", parameter)))
        or type(limit) is not int
        or not 1 <= limit <= 100
    ):
        raise ReferenceError("Choose one pagination method and a page cap from 1 to 100.")
    return values


def _next_page(current, target, original):
    if (
        not isinstance(target, str)
        or len(target) > 1024
        or any(char.isspace() or not char.isprintable() or char == "\\" for char in target)
    ):
        raise ReferenceError("Invalid reference next link.")
    try:
        candidate = urljoin(current, target)
        parts = urlsplit(candidate)
        origin = urlsplit(original)
        same = (parts.scheme, parts.hostname, parts.port, parts.path) == (
            origin.scheme,
            origin.hostname,
            origin.port,
            origin.path,
        )
    except ValueError:
        same = False
    if not same or parts.username is not None or parts.fragment:
        raise ReferenceError("Reference next links must stay on the approved endpoint.")
    return candidate


def _pages(url, read, options, first_only):
    parameter = options["page_parameter"]
    visited = set()
    current = url
    for page in range(1, options["page_cap"] + 1):
        if parameter:
            current = f"{url}?{urlencode({parameter: page})}"
        if current in visited:
            raise ReferenceError("Reference pagination repeated a page.")
        visited.add(current)
        document = read(current)
        items = lookup(document, options["items"])
        if not isinstance(items, list):
            raise ReferenceError("The configured reference item list is missing.")
        yield from items
        if first_only:
            return
        if parameter:
            if not items:
                return
        elif next_path := options["next_link"]:
            target = lookup(document, next_path, None)
            if target in (None, ""):
                return
            current = _next_page(current, target, url)
        else:
            return
    raise ReferenceError("Reference pagination reached its configured page cap.")


def fetch_json_tree(base, root, options, read, *, root_only=False):
    """Read a vocabulary tree breadth first, following the child path for each code.

    Every item needs a text code and label. Duplicates, an item under the wrong parent, more than MAX_ROWS
    rows or a code unsafe in a path are refused. With `root_only`, only the first page of the root list is
    read and returned unvalidated.
    """
    options = tree_options(options, root)
    path = options["path"].replace("{root}", root)
    child_path = options["children_path"].replace("{root}", root)
    pending = deque([(base + path, "")])
    rows = []
    seen = set()
    while pending:
        url, expected_parent = pending.popleft()
        for item in _pages(url, read, options, root_only):
            code, label = (lookup(item, options[key]) for key in ("code", "label"))
            parent = lookup(item, options["parent"], None) if options["parent"] else expected_parent
            if not isinstance(code, str) or not isinstance(label, str):
                raise ReferenceError("Reference items require text codes and labels.")
            parent = "" if parent is None else parent
            if code in seen or len(seen) >= MAX_ROWS or (expected_parent and parent != expected_parent):
                raise ReferenceError("Invalid, duplicate or excessive reference rows.")
            seen.add(code)
            rows.append({"code": code, "label": label, "parent_code": parent})
            if child_path and not root_only:
                if not CODE_IN_PATH.fullmatch(code):
                    raise ReferenceError("A reference code is invalid for a child path.")
                pending.append((base + child_path.replace("{parent}", code), code))
    return rows if root_only else validate_rows(rows)
