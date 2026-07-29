#!/bin/sh
set -eu

fail_closed() {
    printf '%s\n' "encrypted PostgreSQL base backup failed" >&2
    exit 78
}

: "${BACKUP_ROOT:?BACKUP_ROOT is required}"
: "${PGHOST:?PGHOST is required}"
: "${PGPORT:=5432}"
: "${PGUSER:?PGUSER is required}"
: "${BACKUP_ENCRYPTION_PASSPHRASE_FILE:?passphrase file is required}"
: "${PITR_RETENTION_DAYS:=35}"

[ "$PITR_RETENTION_DAYS" -ge 35 ] || fail_closed
[ -r "$BACKUP_ENCRYPTION_PASSPHRASE_FILE" ] || fail_closed
case "$BACKUP_ROOT" in
    /*) ;;
    *) fail_closed ;;
esac

umask 077
mkdir -p "$BACKUP_ROOT"
work_dir="$(mktemp -d "$BACKUP_ROOT/.base-backup.XXXXXX")"
cleanup() {
    rm -rf -- "$work_dir"
}
trap cleanup EXIT HUP INT TERM

backup_name="base-$(date -u +%Y%m%dT%H%M%SZ)"
plain_dir="$work_dir/plain"
mkdir "$plain_dir"

pg_basebackup \
    --host="$PGHOST" \
    --port="$PGPORT" \
    --username="$PGUSER" \
    --pgdata="$plain_dir" \
    --format=plain \
    --wal-method=stream \
    --checkpoint=fast \
    --manifest-checksums=SHA256 \
    --no-password

plain_archive="$work_dir/$backup_name.tar"
tar -C "$plain_dir" -cf "$plain_archive" .
openssl enc -aes-256-cbc -pbkdf2 -salt \
    -pass "file:$BACKUP_ENCRYPTION_PASSPHRASE_FILE" \
    -in "$plain_archive" \
    -out "$work_dir/$backup_name.tar.enc"
rm -f -- "$plain_archive"
(
    cd "$work_dir"
    sha256sum "$backup_name.tar.enc" >"$backup_name.tar.enc.sha256"
)

mv "$work_dir/$backup_name.tar.enc" "$BACKUP_ROOT/$backup_name.tar.enc"
mv "$work_dir/$backup_name.tar.enc.sha256" "$BACKUP_ROOT/$backup_name.tar.enc.sha256"

find "$BACKUP_ROOT" -type f \
    \( -name 'base-*.tar.enc' -o -name 'base-*.tar.enc.sha256' \) \
    -mtime "+$PITR_RETENTION_DAYS" -delete
