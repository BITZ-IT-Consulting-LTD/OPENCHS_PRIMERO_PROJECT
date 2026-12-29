#!/bin/sh
set -e

if [ -n "$DB_HOST" ]; then
    echo "Waiting for database at $DB_HOST:${DB_PORT:-5432}..."
    python - <<'PY'
import os, socket, time
host, port = os.environ["DB_HOST"], int(os.environ.get("DB_PORT", "5432"))
for _ in range(60):
    try:
        socket.create_connection((host, port), timeout=2).close()
        break
    except OSError:
        time.sleep(1)
else:
    raise SystemExit(f"Timed out waiting for {host}:{port}")
PY
fi

# Refuse to start an unsafe production configuration (primero/checks.py).
python manage.py check --fail-level ERROR

# Only the web service migrates; the worker and scheduler set SKIP_MIGRATIONS=1.
# With the database roles of deploy/db_roles.sql, migrations run as DB_MIGRATE_USER (the schema
# owner) and the services run as the unprivileged DB_USER.
# Migrations get looser database timeouts than the services: no statement limit, a minute to take a lock.
if [ "${SKIP_MIGRATIONS:-0}" != "1" ]; then
    (
        # A subshell, so the migration role never leaks into the service started below.
        if [ -n "${DB_MIGRATE_USER:-}" ]; then
            export DB_USER="$DB_MIGRATE_USER"
            # The migration password can be a file too (DB_MIGRATE_PASSWORD_FILE); only one DB_PASSWORD form may be set.
            if [ -n "${DB_MIGRATE_PASSWORD_FILE:-}" ]; then
                export DB_PASSWORD_FILE="$DB_MIGRATE_PASSWORD_FILE"
                unset DB_PASSWORD
            else
                export DB_PASSWORD="${DB_MIGRATE_PASSWORD:-}"
                unset DB_PASSWORD_FILE
            fi
        fi
        export DB_STATEMENT_TIMEOUT_MS=0 DB_LOCK_TIMEOUT_MS=60000 DB_IDLE_IN_TX_TIMEOUT_MS=600000
        python manage.py migrate --noinput
    )
    python manage.py collectstatic --noinput >/dev/null
fi

python manage.py check --database default --fail-level ERROR

exec "$@"
