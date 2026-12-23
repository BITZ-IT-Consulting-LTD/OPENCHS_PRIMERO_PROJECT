#!/usr/bin/env python3
"""Send a scenario's synthetic test data to a gateway and follow the result (Lesotho runs, level 3).

The D2/D3 scenarios (docs/evidence/scenarios.yaml) are proven against the mock Primero API by the
test suite. To repeat one on the Lesotho test system, point this script at a gateway that is
configured for Lesotho and send the same input file the test uses:

  GATEWAY_URL=http://localhost:8000 GATEWAY_KEY=ochs_... \\
    scripts/replay_scenario.py create docs/evidence/test-data/REF-01_complete.json

  scripts/replay_scenario.py validate docs/evidence/test-data/ABR-03_invalid.json   # checks only, sends nothing
  scripts/replay_scenario.py update  LSR-... docs/evidence/test-data/UPD-01_extra_information.update.json
  scripts/replay_scenario.py consent LSR-... docs/evidence/test-data/CON-03_withdraw_after_referral.consent.json

Each create gets a run suffix on `openchs_referral_id` and `case.id` (default: the time), so a scenario
can be repeated without being refused as a duplicate; pass --suffix "" to send the file unchanged.
The script prints HTTP statuses, operation statuses, field paths and codes, and the CPIMS+ display ID:
never case content. Copy what it prints into docs/evidence/lesotho-results.yaml.

Environment: GATEWAY_URL (default http://localhost:8000), GATEWAY_KEY (client key from
`manage.py primero_client_key create <name>`). Standard library only.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime

API = "/api/primero/v1"
SETTLED = {"delivered", "failed", "needs_action", "cancelled"}


def call(method: str, path: str, body: dict | None = None, *, key: str | None = None) -> tuple[int, dict]:
    base = os.environ.get("GATEWAY_URL", "http://localhost:8000").rstrip("/")
    token = os.environ.get("GATEWAY_KEY")
    if not token:
        sys.exit("Set GATEWAY_KEY to an OPENCHS client key of the gateway.")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if key:
        headers["Idempotency-Key"] = key
    request = urllib.request.Request(base + API + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read() or b"{}")
        except ValueError:
            return error.code, {}


def show(status: int, body: dict) -> None:
    """Print what can be shared: statuses, references, field paths and codes."""
    error = body.get("error") or {}
    print(f"HTTP {status}")
    for key in ("operation_id", "referral_ref", "status", "display_status", "business_status", "valid"):
        if key in body:
            print(f"  {key}: {body[key]}")
    if error:
        print(f"  error: {error.get('code')}")
    for issue in error.get("fields", []) + body.get("issues", []):
        print(f"  field: {issue.get('path')} -> {issue.get('code')}")


def follow(operation_id: str, wait_seconds: int) -> None:
    """Poll the operation until it settles or the wait runs out (retries can take hours)."""
    deadline = time.monotonic() + wait_seconds
    last = None
    while True:
        status, body = call("GET", f"/operations/{operation_id}")
        current = (body.get("status"), body.get("needs_action"))
        if current != last:
            needs = body.get("needs_action") or {}
            print(
                f"  {datetime.now(UTC):%H:%M:%S} {body.get('status')} ({body.get('display_status')})"
                f" attempts={body.get('attempts')} cpims_display_id={body.get('primero_case_display_id')}"
                + (f" needs_action={needs.get('code')}:{needs.get('detail')}" if needs else "")
            )
            last = current
        if status != 200 or body.get("status") in SETTLED or time.monotonic() > deadline:
            return
        time.sleep(3)


def with_suffix(body: dict, suffix: str) -> dict:
    if suffix:
        body["referral"]["openchs_referral_id"] += f"-{suffix}"
        body["case"]["id"] += f"-{suffix}"
    return body


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("create", "validate", "update", "consent"))
    parser.add_argument("args", nargs="+", metavar="[REFERRAL_REF] FILE")
    parser.add_argument("--suffix", default=datetime.now(UTC).strftime("%m%d%H%M%S"))
    parser.add_argument("--wait", type=int, default=120, help="Seconds to follow the operation (default 120)")
    opts = parser.parse_args()

    *ref, path = opts.args
    with open(path, encoding="utf-8") as fh:
        body = json.load(fh)
    key = f"replay-{uuid.uuid4().hex}"
    if opts.action in ("create", "validate"):
        body = with_suffix(body, opts.suffix)
        print(f"openchs_referral_id: {body['referral']['openchs_referral_id']}")
        if opts.action == "validate":
            show(*call("POST", "/referrals/validate", body))
            return 0
        status, answer = call("POST", "/referrals", body, key=key)
    else:
        if len(ref) != 1:
            parser.error(f"{opts.action} needs REFERRAL_REF FILE")
        path_suffix = "updates" if opts.action == "update" else "consent"
        status, answer = call("POST", f"/referrals/{ref[0]}/{path_suffix}", body, key=key)
    print(f"idempotency_key: {key}")
    show(status, answer)
    if answer.get("operation_id"):
        follow(answer["operation_id"], opts.wait)
    return 0 if status < 400 else 1


if __name__ == "__main__":
    sys.exit(main())
