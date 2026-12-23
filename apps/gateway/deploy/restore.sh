#!/usr/bin/env bash
# Restore a gateway backup into a database (System Design Document, section 16.6).
#
#   deploy/restore.sh BACKUP_FILE TARGET_DB            # into a NEW database
#   deploy/restore.sh BACKUP_FILE TARGET_DB --replace  # drop TARGET_DB first
#
# Decrypts by extension (.age needs RESTORE_AGE_IDENTITY, .gpg uses the gpg keyring), then pg_restore with
# --exit-on-error: a partial restore is a failure, never a silent success. The live database name is refused
# unless RESTORE_CONFIRM_LIVE=yes, so a drill cannot overwrite production by a typing slip.
#
# After restoring into a database that is going to serve traffic, run the grant section of deploy/db_roles.sql
# (the dump is taken with --no-owner --no-acl), then `manage.py primero_check --audit` and follow 10.8 (OPENCHS
# resubmits what the older backup does not contain; `primero_ops verify-since` finds what Primero lacks).
#
# Environment: PGHOST PGPORT PGUSER PGPASSWORD (a role that may create databases), COMPOSE_DB_SERVICE and
# COMPOSE_FILES as in backup.sh, LIVE_DB (default: gateway) names the database this script must not touch.
set -euo pipefail
umask 077

[ $# -ge 2 ] || { sed -n '2,14p' "$0"; exit 2; }
file="$1"; target="$2"; replace="${3:-}"
export PGUSER="${PGUSER:-gateway}"
live="${LIVE_DB:-gateway}"
SERVICE="${COMPOSE_DB_SERVICE:-}"

[ -f "$file" ] || { echo "no such file: $file" >&2; exit 2; }
case "$target" in *[!A-Za-z0-9_]*|'') echo "TARGET_DB may contain letters, digits and underscore only" >&2; exit 2 ;; esac
if [ "$target" = "$live" ] && [ "${RESTORE_CONFIRM_LIVE:-}" != "yes" ]; then
    echo "Refusing to restore over the live database '$live' (set RESTORE_CONFIRM_LIVE=yes if that is the intent)." >&2
    exit 2
fi

pg() {
    local tool="$1"; shift
    if [ -n "$SERVICE" ]; then
        # shellcheck disable=SC2086
        docker compose ${COMPOSE_FILES:-} exec -T "$SERVICE" "$tool" -U "$PGUSER" "$@"
    else
        "$tool" "$@"
    fi
}

if [ -f "$file.sha256" ]; then
    (cd "$(dirname "$file")" && sha256sum -c "$(basename "$file").sha256" >/dev/null) \
        || { echo "checksum mismatch: the backup is damaged" >&2; exit 1; }
fi

case "$file" in
    *.age) decrypt=(age -d -i "${RESTORE_AGE_IDENTITY:?set RESTORE_AGE_IDENTITY to the age identity file}") ;;
    *.gpg) decrypt=(gpg --batch --decrypt) ;;
    *)     decrypt=(cat) ;;
esac

exists="$(pg psql -d postgres -Atc "SELECT 1 FROM pg_database WHERE datname = '$target'" || true)"
if [ -n "$exists" ]; then
    [ "$replace" = "--replace" ] || { echo "database '$target' exists; use --replace to drop it first" >&2; exit 1; }
    pg psql -d postgres -qc "DROP DATABASE \"$target\" WITH (FORCE)"
fi
pg createdb "$target"

"${decrypt[@]}" < "$file" | pg pg_restore -d "$target" --no-owner --no-acl --exit-on-error
echo "restored $(basename "$file") into $target"
