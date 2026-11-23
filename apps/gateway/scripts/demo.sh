#!/usr/bin/env sh
# End-to-end demo: one synthetic referral through the gateway.
#
#   scripts/demo.sh                 deliver one synthetic referral
#   scripts/demo.sh lost_after_commit
#                                   same, with a mock fault (see section 17.2 of the design)
#
# Against the mock Primero (PRIMERO_MOCK_ENABLED=True) any scenario works. Against a real
# Primero test environment only the default run is possible, and the referral is synthetic.
#
# Needs: the stack running (docker compose up -d) and curl.
set -eu
cd "$(dirname "$0")/.."

BASE=${GATEWAY_URL:-http://localhost:8000}
API=$BASE/api/primero/v1
MOCK=$BASE/mock-primero/api/v2
SCENARIO=${1:-ok_204}
RUN=$(date +%s)

field() { sed -n "s/.*\"$1\":\"\([^\"]*\)\".*/\1/p"; }
set_scenario() {
  if [ "$MOCKED" = yes ]; then
    curl -sf -X PUT "$MOCK/_scenario" -H 'Content-Type: application/json' -d "{\"scenario\": \"$1\"}" >/dev/null
  fi
}

# The mock answers on the gateway itself when PRIMERO_MOCK_ENABLED=True.
MOCKED=no
if curl -sf -o /dev/null -X PUT "$MOCK/_scenario" -H 'Content-Type: application/json' -d '{"scenario": "ok_204"}'; then
  MOCKED=yes
elif [ "$SCENARIO" != ok_204 ]; then
  echo "Fault scenarios need the mock Primero (PRIMERO_MOCK_ENABLED=True)." >&2
  exit 1
fi

KEY=$(docker compose exec -T backend python manage.py primero_client_key create "demo-$RUN" | grep -o 'ochs_[^ ]*')
echo "1. Client key issued for demo-$RUN"

if [ "$MOCKED" = yes ]; then
  set_scenario "$SCENARIO"
  echo "2. Mock Primero scenario: $SCENARIO"
else
  echo "2. Real Primero: no fault injection"
fi

BODY=$(sed "s/R-000123/R-$RUN/" docs/examples/create_referral.json)
ACCEPTED=$(curl -s -X POST "$API/referrals" -H "Authorization: Bearer $KEY" \
  -H "Idempotency-Key: demo-$RUN" -H 'Content-Type: application/json' -d "$BODY")
echo "3. POST /referrals -> $ACCEPTED"
STATUS_URL=$BASE$(echo "$ACCEPTED" | field status_url)

# Poll an operation until it settles; restores the mock once a faulty call is in flight.
watch() {
  LAST=""
  for _ in $(seq 1 90); do
    OP=$(curl -s "$1" -H "Authorization: Bearer $KEY")
    NOW=$(echo "$OP" | field status)
    [ "$NOW" != "$LAST" ] && echo "   $(date +%T) $NOW ($(echo "$OP" | field display_status))  $OP" && LAST=$NOW
    case "$NOW" in delivered|failed|needs_action|cancelled) return ;; esac
    if [ "$NOW" = sending ] && [ "$SCENARIO" != ok_204 ]; then
      set_scenario ok_204
      SCENARIO=ok_204
      echo "   $(date +%T) (mock Primero restored; the in-flight call still hits the fault)"
    fi
    sleep 1
  done
}

echo "4. Polling $STATUS_URL"
watch "$STATUS_URL"

if [ "$LAST" = delivered ]; then
  REF=$(echo "$ACCEPTED" | field referral_ref)
  UPDATE=$(curl -s -X POST "$API/referrals/$REF/updates" -H "Authorization: Bearer $KEY" \
    -H "Idempotency-Key: demo-$RUN-update" -H 'Content-Type: application/json' -d @docs/examples/send_update.json)
  echo "5. POST /referrals/$REF/updates (follow-up note) -> $UPDATE"
  watch "$BASE$(echo "$UPDATE" | field status_url)"
fi

set_scenario ok_204
echo "6. Audit chain: $(docker compose exec -T backend python manage.py primero_check --audit 2>/dev/null | grep audit_chain)"
