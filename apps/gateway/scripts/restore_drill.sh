#!/usr/bin/env bash
# Restore drill (System Design Document, section 16.6): prove that a backup restores, that the audit chain verifies,
# and that recovery from an OLDER backup works without duplicate cases (10.8).
#
#   scripts/restore_drill.sh                   # full drill against the development stack and its mock Primero
#   scripts/restore_drill.sh --backup FILE     # restore a real backup into a scratch database and check it
#
# Full drill (needs the running stack with PRIMERO_MOCK_ENABLED=True; every record is synthetic):
#   1. Deliver referral R1, take a backup.            2. Deliver R2, so the live database is newer than the backup.
#   3. Restore the backup into a scratch database (gateway_drill): R2 is "lost".
#   4. `primero_check --audit` on the scratch database: the hash chain verifies.
#   5. `primero_ops verify-since`: R1 is present in Primero.
#   6. As OPENCHS would (10.8): resubmit R2 with the SAME Idempotency-Key and body to the restored gateway, run the
#      worker once, and show that Primero still holds exactly one case and one referral for R2 (the deterministic case UUID
#      meets reconciliation: no duplicate).
#
# --backup FILE mode (also for production, where nothing is delivered): steps 3 to 5 only, with
# `verify-since --dry-run`, and the row counts of the restored tables. Never starts a worker.
#
# Environment: COMPOSE_FILES (e.g. "-f docker-compose.yml"), DRILL_DB (default gateway_drill),
# KEEP_DRILL_DB=1 to keep the scratch database, RESTORE_AGE_IDENTITY for an encrypted FILE,
# PGUSER (default: the stack's DB_USER, which must be allowed to create databases).
set -euo pipefail
cd "$(dirname "$0")/.."

COMPOSE="docker compose ${COMPOSE_FILES:-}"
DRILL_DB="${DRILL_DB:-gateway_drill}"
BACKUP_FILE=""
[ "${1:-}" = "--backup" ] && BACKUP_FILE="${2:?--backup needs a file}"

step() { printf '\n== %s\n' "$*"; }
fail() { printf 'DRILL FAILED: %s\n' "$*" >&2; exit 1; }
live() { $COMPOSE exec -T backend "$@"; }
scratch() { $COMPOSE exec -T -e DB_NAME="$DRILL_DB" -e SKIP_MIGRATIONS=1 backend "$@"; }
field() { sed -n "s/.*\"$1\":\"\([^\"]*\)\".*/\1/p"; }

DB_USER="$(live printenv DB_USER | tr -d '\r')"
LIVE_DB="$(live printenv DB_NAME | tr -d '\r')"
MOCKED="$(live printenv PRIMERO_MOCK_ENABLED | tr -d '\r' || true)"
export PGUSER="${PGUSER:-$DB_USER}" COMPOSE_DB_SERVICE=db LIVE_DB PGDATABASE="$LIVE_DB"
export COMPOSE_FILES="${COMPOSE_FILES:-}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"; [ "${KEEP_DRILL_DB:-0}" = "1" ] || $COMPOSE exec -T db psql -U "$PGUSER" -d postgres -qc "DROP DATABASE IF EXISTS \"$DRILL_DB\" WITH (FORCE)" >/dev/null 2>&1 || true' EXIT

if [ -z "$BACKUP_FILE" ]; then
    case "$MOCKED" in True|true|1) ;; *) fail "the full drill needs the mock Primero (PRIMERO_MOCK_ENABLED=True); use --backup FILE for a real backup" ;; esac
    BASE="${GATEWAY_URL:-http://localhost:8000}"
    API="$BASE/api/primero/v1"
    RUN="$(date +%s)"
    CLIENT="drill-$RUN"

    submit() {  # $1 = n: POST referral R-<RUN>-<n> with a fixed key, print the accepted body
        # a distinct OPENCHS case per referral: a second referral of the same case is refused (case_already_referred)
        sed -e "s/R-000123/R-$RUN-$1/" -e "s/\"id\": \"900001\"/\"id\": \"9$RUN$1\"/" docs/examples/create_referral.json > "$WORK/body-$1.json"
        curl -sf -X POST "$API/referrals" -H "Authorization: Bearer $KEY" -H "Idempotency-Key: drill-$RUN-$1" \
            -H 'Content-Type: application/json' --data-binary "@$WORK/body-$1.json"
    }
    settle() {  # $1 = status url
        for _ in $(seq 1 90); do
            now="$(curl -s "$BASE$1" -H "Authorization: Bearer $KEY" | field status)"
            case "$now" in delivered) return 0 ;; failed|needs_action|cancelled) fail "operation ended $now" ;; esac
            sleep 1
        done
        fail "operation did not settle"
    }

    step "1. Deliver R1, then back up"
    T_START="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    KEY="$(live python manage.py primero_client_key create "$CLIENT" | grep -o 'ochs_[^ ]*' | tr -d '\r')"
    ACCEPTED1="$(submit 1)"; settle "$(echo "$ACCEPTED1" | field status_url)"
    echo "R1 delivered"
    BACKUP_DIR="$WORK" BACKUP_ALLOW_UNENCRYPTED=1 deploy/backup.sh
    BACKUP_FILE="$(ls "$WORK"/gateway-*.dump)"

    step "2. Deliver R2 (the live database is now newer than the backup)"
    ACCEPTED2="$(submit 2)"; settle "$(echo "$ACCEPTED2" | field status_url)"
    echo "R2 delivered"
    FULL=1
else
    FULL=0
fi

step "3. Restore into scratch database $DRILL_DB"
deploy/restore.sh "$BACKUP_FILE" "$DRILL_DB" --replace

step "4. Audit chain of the restored database"
OUT="$(scratch python manage.py primero_check --audit 2>&1 || true)"
echo "$OUT" | grep -E '"audit_chain"|"audit_events_checked"'
echo "$OUT" | grep -q '"audit_chain": "ok"' || fail "the audit chain of the restored database does not verify"
for table in primero_referral primero_operation primero_audit_event; do
    echo "$table: $($COMPOSE exec -T db psql -U "$PGUSER" -d "$DRILL_DB" -Atc "SELECT count(*) FROM $table" | tr -d '\r') rows"
done

if [ "$FULL" = 0 ]; then
    step "5. verify-since (read-only, --dry-run) against Primero"
    scratch python manage.py primero_ops verify-since 1970-01-01T00:00:00Z --dry-run || echo "verify-since reported differences (expected after restoring an old backup into a newer Primero)"
    printf '\nDRILL OK: backup restored, audit chain verified.\n'
    exit 0
fi

step "5. verify-since: what the backup recorded as delivered is present in Primero"
scratch python manage.py primero_ops verify-since "$T_START" --dry-run --by drill | tail -1

step "6. OPENCHS resubmits R2 to the restored gateway (same key, same body), worker runs once"
KEY2="$(scratch python manage.py primero_client_key rotate "$CLIENT" | grep -o 'ochs_[^ ]*' | tr -d '\r')"
# The body is sent through the restored gateway's own API with Django's test client (no second server needed).
$COMPOSE exec -T -e DB_NAME="$DRILL_DB" -e SKIP_MIGRATIONS=1 -e KEY="$KEY2" -e IDEM="drill-$RUN-2" backend \
    python manage.py shell --no-imports -c "
import json, os, sys
from django.test import Client
body = sys.stdin.read()
r = Client(HTTP_HOST='localhost').post('/api/primero/v1/referrals', data=body, content_type='application/json',
    HTTP_AUTHORIZATION='Bearer ' + os.environ['KEY'], HTTP_IDEMPOTENCY_KEY=os.environ['IDEM'])
print('resubmitted R2 ->', r.status_code, json.loads(r.content).get('referral_ref', '?'))
" < "$WORK/body-2.json"
scratch python manage.py primero_worker --once >/dev/null 2>&1 || true
CASES="$(scratch python manage.py shell --no-imports -c "
from primero.models import Operation, Referral
r = Referral.objects.get(openchs_referral_id='R-$RUN-2')
ops = list(Operation.objects.filter(referral=r).values_list('status', flat=True))
print('R2 in the restored gateway: operations', ops, 'referrals with this id', Referral.objects.filter(openchs_referral_id='R-$RUN-2').count())
print('UUID', r.primero_case_uuid)
" | tr -d '\r')"
echo "$CASES" | grep -v '^UUID'
echo "$CASES" | grep -q "\['delivered'\]" || fail "R2 was not delivered again after the restore"
UUID="$(echo "$CASES" | sed -n 's/^UUID //p')"
REFS="$(live python -c "
import base64, json, os, urllib.request
t = base64.b64encode(f\"{os.environ['PRIMERO_USERNAME']}:{os.environ['PRIMERO_PASSWORD']}\".encode()).decode()
req = urllib.request.Request(os.environ['PRIMERO_BASE_URL'] + '/cases/$UUID/referrals', headers={'Authorization': 'Basic ' + t})
print(len(json.load(urllib.request.urlopen(req))['data']))
" | tr -d '\r')"
echo "Primero holds $REFS referral for the case $UUID"
[ "$REFS" = "1" ] || fail "expected exactly one referral on the case, found $REFS (read-before-refer, section 8.7)"

step "7. verify-since after recovery"
scratch python manage.py primero_ops verify-since "$T_START" --dry-run --by drill | tail -1
printf '\nDRILL OK: restored from an older backup, audit chain verified, R2 resubmitted and delivered with no duplicate.\n'
