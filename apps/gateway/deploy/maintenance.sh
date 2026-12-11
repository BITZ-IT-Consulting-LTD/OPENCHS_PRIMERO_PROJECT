#!/bin/sh
# Daily maintenance for the `maintenance` compose service (docker-compose.prod.yml).
#
# Runs `manage.py primero_purge` once a day at PURGE_HOUR_UTC (default 2) as the database role the container
# was given (DB_USER = MAINT_DB_USER, i.e. gateway_maint; see deploy/db_roles.sql). Each run is a fresh process,
# so a database restart never leaves it holding a dead connection. A failed run is logged and retried the next
# day; the exit status of a run is never fatal for the loop. Output is counts only.
#
# Host cron alternative (no maintenance service):
#   0 2 * * *  cd /opt/gateway && docker compose run --rm -e DB_USER=gateway_maint -e DB_PASSWORD=... \
#              -e SKIP_MIGRATIONS=1 backend python manage.py primero_purge
set -eu

HOUR=${PURGE_HOUR_UTC:-2}
case "$HOUR" in ''|*[!0-9]*) echo "PURGE_HOUR_UTC must be 0-23" >&2; exit 2 ;; esac
HOUR=$(expr "$HOUR" + 0)  # "08" -> 8: printf would read a leading zero as octal
[ "$HOUR" -le 23 ] || { echo "PURGE_HOUR_UTC must be 0-23" >&2; exit 2; }

stop=0
trap 'stop=1; [ -n "${sleeper:-}" ] && kill "$sleeper" 2>/dev/null || true' TERM INT

next_run() {
    now=$(date -u +%s)
    target=$(date -u -d "today $(printf '%02d' "$HOUR"):00" +%s)
    [ "$target" -le "$now" ] && target=$((target + 86400))
    echo $((target - now))
}

while [ "$stop" -eq 0 ]; do
    wait_s=$(next_run)
    echo "maintenance: next purge in ${wait_s}s"
    sleep "$wait_s" &
    sleeper=$!
    wait "$sleeper" || true
    sleeper=
    [ "$stop" -eq 1 ] && break
    if python manage.py primero_purge --by maintenance; then
        echo "maintenance: purge finished"
    else
        echo "maintenance: purge FAILED (see above); retrying tomorrow" >&2
    fi
done
