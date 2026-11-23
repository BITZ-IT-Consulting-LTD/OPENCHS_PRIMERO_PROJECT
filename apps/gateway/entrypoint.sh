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

# Only the web service migrates; the worker sets SKIP_MIGRATIONS=1.
if [ "${SKIP_MIGRATIONS:-0}" != "1" ]; then
    python manage.py migrate --noinput
    python manage.py collectstatic --noinput >/dev/null
fi

exec "$@"
