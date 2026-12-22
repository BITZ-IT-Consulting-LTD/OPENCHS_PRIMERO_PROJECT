#!/usr/bin/env python3
"""Send OPENCHS cases to the gateway as Create Referrals (reference OPENCHS-side client).

Reads the case, its first client and its reporter from the OPENCHS API, builds the
request in section 6 of the System Design Document (docs/examples/create_referral.json),
posts it with an Idempotency-Key and follows the operation until it settles.

With --check, each case is built the same way and posted to POST /referrals/validate, which
sends nothing to Primero. One line per case, then a MISMATCH SUMMARY grouped by path and
code (with the offending OPENCHS code values for code fields) to turn into mapping rows.

Prints field names, codes and statuses only, never case content. Standard library only.

Environment:
  OPENCHS_URL       e.g. https://helpline.example.org/helpline/
  OPENCHS_USER      OPENCHS user (the referral is recorded as initiated by this user)
  OPENCHS_PASSWORD
  GATEWAY_URL       default http://localhost:8000
  GATEWAY_KEY       client key from `manage.py primero_client_key create <name>`

Examples:
  scripts/openchs_send_referral.py <case-id> --service child_protection_service --dry-run
  scripts/openchs_send_referral.py <case-id> --service child_protection_service --consent given
  scripts/openchs_send_referral.py <case-id> <case-id> --ids-file ids.txt --service child_protection_service --check
  scripts/openchs_send_referral.py --services
"""

import argparse
import base64
import http.cookiejar
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import UTC, datetime

CONSENT_STATES = ("given", "declined", "withdrawn", "not_obtainable")
CATEGORY_LEVELS = ("cat_id_1", "cat_id_2", "cat_id_3", "cat_id_4")
CASE_FIELDS = ("id", "narrative", "created_on", *CATEGORY_LEVELS, "reporter_phone")
CLIENT_FIELDS = (
    "contact_fullname",
    "contact_sex_id",
    "contact_age",
    "contact_dob",
    "contact_location_id_2",
    "contact_phone",
)
CODE_PATHS = (
    *(f"case.{c}" for c in CATEGORY_LEVELS),
    "case.clients[0].contact_sex_id",
    "case.clients[0].contact_location_id_2",
)
TERMINAL = {"delivered", "failed", "needs_action", "cancelled"}


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if not value:
        sys.exit(f"Set {name} in the environment.")
    return value


class OpenChs:
    """Minimal OPENCHS API client: Basic login then a session cookie."""

    def __init__(self, base: str, user: str, password: str):
        self.base = base.rstrip("/") + "/api/"
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        self._get("", {"Authorization": f"Basic {token}"})

    def _get(self, path: str, extra: dict | None = None, attempts: int = 3) -> dict:
        # The ngrok header is ignored by other hosts; it skips ngrok's interstitial page on tunnelled test servers.
        headers = {"Accept": "application/json", "ngrok-skip-browser-warning": "1", **(extra or {})}
        request = urllib.request.Request(self.base + path, headers=headers)
        for attempt in range(1, attempts + 1):
            try:
                with self.opener.open(request, timeout=30) as response:
                    return json.loads(response.read())
            except (urllib.error.URLError, ConnectionError) as exc:  # reads are safe to repeat
                if attempt == attempts:
                    sys.exit(f"OPENCHS unreachable: {type(exc).__name__}")
                time.sleep(2 * attempt)
        return {}

    def case(self, case_id: str) -> tuple[dict, list[dict], str]:
        """The case row, its clients and the consent recorded on the CPIMS+ panel."""
        data = self._get(f"cases/{case_id}")
        rows = rows_of(data, "cases")
        if not rows:
            raise LookupError("not found or not visible to this user")
        consent = self._get(f"cpims/status?case_id={case_id}").get("consent") or ""
        return rows[0], rows_of(data, "clients"), consent


def rows_of(data: dict, name: str) -> list[dict]:
    """OPENCHS returns rows as arrays plus a `<name>_k` map of field -> [column, ...]."""
    columns = data.get(f"{name}_k") or {}
    return [{field: row[int(meta[0])] for field, meta in columns.items()} for row in data.get(name) or []]


def build_request(args, case: dict, clients: list[dict], consent: str, user: str) -> dict:
    client = clients[0] if clients else {}
    status = args.consent or consent.lower().replace(" ", "_")
    if status not in CONSENT_STATES:
        raise ValueError("consent is not recorded on the case; pass --consent")
    basis = args.basis or ("consent" if status == "given" else "vital_interests")
    return {
        "referral": {
            "openchs_referral_id": args.referral_id or f"OCHS-{case['id']}-GW{int(time.time())}",
            "service_code": args.service,
            "initiated_by": user,
            "confirmed_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "emergency": args.emergency,
            "partial": False,
            "reporter_anonymous": args.anonymous,
            "supervisor_consulted": bool(args.supervisor),
            "abr_id": client.get("abr_id") or "",
            "consent": {
                "status": status,
                "lawful_basis": basis,
                "obtained_from": args.obtained_from,
                "supervisor_authorised_by": args.supervisor,
            },
        },
        "case": {
            **{field: case.get(field, "") for field in CASE_FIELDS},
            "clients": [{field: client.get(field, "") for field in CLIENT_FIELDS}] if client else [],
        },
    }


def describe(body: dict) -> None:
    """Which fields carry a value, without showing any value (codes are shown)."""
    case, client = body["case"], (body["case"]["clients"] or [{}])[0]
    codes = {*CATEGORY_LEVELS, "contact_sex_id", "contact_location_id_2"}

    def show(name, value):
        if name in codes:
            return value or "(blank)"
        return "set" if value not in ("", None, "0") else ("0 = not recorded" if value == "0" else "(blank)")

    print("  case:   " + ", ".join(f"{k}={show(k, v)}" for k, v in case.items() if k != "clients"))
    print("  client: " + (", ".join(f"{k}={show(k, v)}" for k, v in client.items()) or "none on this case"))
    referral = body["referral"]
    print(
        f"  referral: service={referral['service_code']} consent={referral['consent']['status']}"
        f"/{referral['consent']['lawful_basis']} emergency={referral['emergency']}"
        f" abr_id={'set' if referral['abr_id'] else '(blank)'}"
    )


def gateway(method: str, url: str, key: str, body: dict | None = None, idem: str | None = None):
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if idem:
        headers["Idempotency-Key"] = idem
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, _json(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, _json(exc.read())


def _json(raw: bytes) -> dict:
    """The body as JSON, or {} for an empty or non-JSON body (an HTML error page from a proxy)."""
    try:
        return json.loads(raw or b"{}")
    except ValueError:
        return {}


def read_ids(ids: list[str], ids_file: str | None) -> list[str]:
    """Case IDs from the command line and an optional file (one per line, `#` comments allowed)."""
    found = list(ids)
    if ids_file:
        with open(ids_file, encoding="utf-8") as handle:
            found += [line.split("#")[0].strip() for line in handle]
    seen: dict[str, None] = {}
    for case_id in found:
        if case_id:
            seen.setdefault(case_id, None)
    return list(seen)


def service_rows(answer: dict) -> list[tuple[str, str]]:
    """(code, name) from GET /services; accepts `name` or `label` per service."""
    return [(s["code"], s.get("name") or s.get("label") or "") for s in answer.get("services") or []]


def value_at(body: dict, path: str):
    """Look up `case.clients[0].contact_sex_id` style paths in a request body."""
    value = body
    for part in path.split("."):
        name, _, index = part.partition("[")
        if not isinstance(value, dict):
            return None
        value = value.get(name)
        if index:
            position = int(index.rstrip("]"))
            value = value[position] if isinstance(value, list) and position < len(value) else None
    return value


class Summary:
    """Counts of mismatches by (path, code), plus offending OPENCHS values for code fields."""

    def __init__(self):
        self.cases = 0
        self.valid = 0
        self.problems: Counter = Counter()
        self.values: dict[str, Counter] = {}

    def add(self, issues: list[dict], body: dict | None = None) -> None:
        self.cases += 1
        if not issues:
            self.valid += 1
        for issue in issues:
            self.problems[(issue["path"], issue["code"])] += 1
            if body is not None and issue["path"] in CODE_PATHS:
                value = value_at(body, issue["path"])
                label = str(value)[:40] if value not in (None, "") else "(blank)"
                self.values.setdefault(issue["path"], Counter())[label] += 1

    def lines(self) -> list[str]:
        out = [f"MISMATCH SUMMARY: {self.valid} of {self.cases} case(s) valid"]
        for (path, code), count in sorted(self.problems.items()):
            out.append(f"  {path}: {code} x{count}")
            for value, n in sorted(self.values.get(path, {}).items()):
                out.append(f"      OPENCHS code {value}: {n}")
        return out


def issue_text(issues: list[dict]) -> str:
    return ", ".join(f"{i['path']}:{i['code']}" for i in issues)


def check_case(base: str, key: str, body: dict) -> list[dict]:
    """POST the request to the dry-run endpoint. Nothing is sent to Primero."""
    status, answer = gateway("POST", f"{base}/api/primero/v1/referrals/validate", key, body)
    if status != 200:
        error = answer.get("error") or {}
        return [{"path": "gateway", "code": f"http_{status}_{error.get('code')}"}]
    issues = answer.get("issues") or []
    if answer.get("sending_blocked"):
        print("  note: the gateway reports sending_blocked (mapping drift); real sends would wait")
    return issues


def send_case(base: str, key: str, case_id: str, body: dict) -> bool:
    idem = f"openchs-{case_id}-{body['referral']['openchs_referral_id']}"
    status, answer = gateway("POST", f"{base}/api/primero/v1/referrals", key, body, idem)
    if status not in (200, 202):
        error = answer.get("error") or {}
        print(f"Gateway refused it ({status} {error.get('code')}): {error.get('message', '')}")
        for item in error.get("fields") or []:
            print(f"  - {item['path']}: {item['code']}")
        return False
    print(f"Gateway accepted it: referral {answer['referral_ref']}, operation {answer['operation_id']}")

    last = None
    for _ in range(120):
        _, op = gateway("GET", base + answer["status_url"], key)
        if op.get("status") != last:
            last = op.get("status")
            detail = op.get("needs_action") or {}
            extra = f" ({detail.get('code')})" if detail else ""
            display = f", Primero case {op['primero_case_display_id']}" if op.get("primero_case_display_id") else ""
            print(f"  {datetime.now().strftime('%H:%M:%S')} {op.get('display_status')}{extra}{display}")
        if last in TERMINAL:
            break
        time.sleep(1)
    else:
        print("  still not settled after 120 s; follow it with GET " + answer["status_url"])
    return last == "delivered"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("case_ids", nargs="*", metavar="case_id")
    parser.add_argument("--ids-file", help="File with one case ID per line")
    parser.add_argument("--service", help="Gateway service code, e.g. child_protection_service")
    parser.add_argument("--services", action="store_true", help="List the gateway's services and exit")
    parser.add_argument("--consent", choices=CONSENT_STATES, help="Default: the consent recorded in OPENCHS")
    parser.add_argument("--basis", choices=("consent", "vital_interests"))
    parser.add_argument("--obtained-from", default="child", choices=("child", "caregiver", "other"))
    parser.add_argument("--supervisor", help="Supervisor who authorised a vital-interests referral")
    parser.add_argument("--emergency", action="store_true")
    parser.add_argument("--anonymous", action="store_true", help="Reporter asked to stay anonymous")
    parser.add_argument("--referral-id", help="OPENCHS referral reference (default OCHS-<case>-GW<time>)")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be sent (field presence only)")
    parser.add_argument("--check", action="store_true", help="Validate every case at the gateway; sends nothing")
    args = parser.parse_args()

    base, key = env("GATEWAY_URL", "http://localhost:8000").rstrip("/"), env("GATEWAY_KEY")
    if args.services:
        _, answer = gateway("GET", f"{base}/api/primero/v1/services", key)
        for code, name in service_rows(answer):
            print(f"{code}  {name}")
        return
    ids = read_ids(args.case_ids, args.ids_file)
    if not ids or not args.service:
        parser.error("give at least one case ID and --service")
    if args.referral_id and len(ids) > 1:
        parser.error("--referral-id works with a single case")

    user = env("OPENCHS_USER")
    openchs = OpenChs(env("OPENCHS_URL"), user, env("OPENCHS_PASSWORD"))
    summary, failed = Summary(), False
    for case_id in ids:
        try:
            case, clients, consent = openchs.case(case_id)
            body = build_request(args, case, clients, consent, user)
        except (LookupError, ValueError) as exc:
            print(f"case {case_id}: skipped, {exc}")
            summary.add([{"path": "openchs", "code": "unreadable_or_no_consent"}])
            failed = True
            continue
        if args.check:
            issues = check_case(base, key, body)
            print(f"case {case_id}: " + ("valid" if not issues else issue_text(issues)))
            summary.add(issues, body)
            failed = failed or bool(issues)
            continue
        print(f"OPENCHS case {case_id} read:")
        describe(body)
        if not args.dry_run:
            failed = not send_case(base, key, case_id, body) or failed
    if args.check:
        print()
        print("\n".join(summary.lines()))
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
