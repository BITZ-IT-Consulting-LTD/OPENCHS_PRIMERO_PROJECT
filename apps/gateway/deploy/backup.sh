#!/usr/bin/env bash
# Logical backup of the gateway database (System Design Document, section 16.6).
#
#   deploy/backup.sh                    # one encrypted dump into $BACKUP_DIR, then retention
#
# pg_dump custom format (-Fc: compressed, selective restore with pg_restore), the standard PostgreSQL tool.
# It is the periodic base of the recovery plan; point-in-time recovery between dumps needs WAL archiving
# (pgBackRest or WAL-G on the database host or the managed service), see 16.6. The dump holds queued
# payloads (encrypted with PRIMERO_PAYLOAD_KEYS) and metadata about children, so it is ENCRYPTED HERE, before it
# leaves the host, with an asymmetric key: the host holds only the public recipient, the private key is escrowed
# apart from the host (16.6).
#
# Environment
#   PGHOST PGPORT PGUSER PGPASSWORD   libpq connection (a role that can read every table, e.g. gateway_migrate).
#   PGDATABASE                        default: gateway
#   COMPOSE_DB_SERVICE                set (e.g. "db") to run pg_dump inside that compose service instead of the host.
#   COMPOSE_FILES                     extra flags for docker compose, e.g. "-f docker-compose.yml -f docker-compose.prod.yml"
#   BACKUP_DIR                        default: ./backups (mode 700)
#   BACKUP_AGE_RECIPIENT              age public key ("age1..."): encrypt with `age` (preferred)
#   BACKUP_GPG_RECIPIENT              or a GnuPG recipient: encrypt with `gpg`
#   BACKUP_ALLOW_UNENCRYPTED=1        development and drills with synthetic data only; otherwise one of the two above is required
#   BACKUP_RETENTION_DAYS             default 14: older dumps (and their .sha256) are deleted after a successful new dump
#   BACKUP_POST_HOOK                  optional command run with the new file as its argument (copy off-site: rclone, rsync, aws s3 cp)
set -euo pipefail
umask 077

export PGUSER="${PGUSER:-gateway}"
DB="${PGDATABASE:-gateway}"
DIR="${BACKUP_DIR:-./backups}"
KEEP_DAYS="${BACKUP_RETENTION_DAYS:-14}"
SERVICE="${COMPOSE_DB_SERVICE:-}"

pg() {
    local tool="$1"; shift
    if [ -n "$SERVICE" ]; then
        # shellcheck disable=SC2086
        docker compose ${COMPOSE_FILES:-} exec -T "$SERVICE" "$tool" -U "$PGUSER" "$@"
    else
        "$tool" "$@"
    fi
}

if [ -n "${BACKUP_AGE_RECIPIENT:-}" ]; then
    encrypt=(age -r "$BACKUP_AGE_RECIPIENT"); suffix=".age"
elif [ -n "${BACKUP_GPG_RECIPIENT:-}" ]; then
    encrypt=(gpg --batch --yes --trust-model always --encrypt -r "$BACKUP_GPG_RECIPIENT"); suffix=".gpg"
elif [ "${BACKUP_ALLOW_UNENCRYPTED:-0}" = "1" ]; then
    echo "WARNING: writing an UNENCRYPTED dump (BACKUP_ALLOW_UNENCRYPTED=1). Synthetic data only." >&2
    encrypt=(cat); suffix=""
else
    echo "Refusing to write an unencrypted backup: set BACKUP_AGE_RECIPIENT or BACKUP_GPG_RECIPIENT." >&2
    exit 2
fi

mkdir -p "$DIR"
chmod 700 "$DIR"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
out="$DIR/gateway-$stamp.dump$suffix"
partial="$out.partial"
trap 'rm -f "$partial"' EXIT

# --no-owner/--no-acl: the dump restores under any role; grants come from deploy/db_roles.sql.
pg pg_dump -d "$DB" -Fc --no-owner --no-acl | "${encrypt[@]}" > "$partial"
[ -s "$partial" ] || { echo "backup is empty" >&2; exit 1; }
mv "$partial" "$out"
(cd "$DIR" && sha256sum "$(basename "$out")" > "$(basename "$out").sha256")
echo "backup written: $out ($(wc -c < "$out") bytes)"

# Retention: only after this dump succeeded, so a failing job never deletes the last good backup.
find "$DIR" -maxdepth 1 -name 'gateway-*.dump*' -mtime +"$KEEP_DAYS" -print -delete | sed 's/^/pruned: /'

if [ -n "${BACKUP_POST_HOOK:-}" ]; then
    $BACKUP_POST_HOOK "$out"
fi
