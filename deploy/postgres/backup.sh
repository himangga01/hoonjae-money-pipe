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

for stale_dir in "$BACKUP_ROOT"/.base-backup.*; do
    [ -e "$stale_dir" ] || continue
    case "$stale_dir" in
        "$BACKUP_ROOT"/.base-backup.*) ;;
        *) fail_closed ;;
    esac
    [ -d "$stale_dir" ] || fail_closed
    rm -rf -- "$stale_dir"
    [ ! -e "$stale_dir" ] || fail_closed
done

work_dir="$(mktemp -d "$BACKUP_ROOT/.base-backup.XXXXXX")"
cleanup() {
    rm -rf -- "$work_dir"
}
trap cleanup EXIT HUP INT TERM

backup_name="base-$(date -u +%Y%m%dT%H%M%SZ)"
[ ! -e "$BACKUP_ROOT/$backup_name.tar.enc" ] || fail_closed
[ ! -e "$BACKUP_ROOT/$backup_name.tar.enc.sha256" ] || fail_closed
archive_pipe="$work_dir/base-backup.tar.pipe"
encrypted_stage="$work_dir/$backup_name.tar.enc.part"
mkfifo "$archive_pipe"

openssl enc -aes-256-cbc -pbkdf2 -salt \
    -pass "file:$BACKUP_ENCRYPTION_PASSPHRASE_FILE" \
    -in "$archive_pipe" \
    -out "$encrypted_stage" &
encryption_pid=$!

backup_status=0
pg_basebackup \
    --host="$PGHOST" \
    --port="$PGPORT" \
    --username="$PGUSER" \
    --pgdata=- \
    --format=tar \
    --wal-method=fetch \
    --checkpoint=fast \
    --manifest-checksums=SHA256 \
    --no-password >"$archive_pipe" || backup_status=$?

encryption_status=0
wait "$encryption_pid" || encryption_status=$?
rm -f -- "$archive_pipe"
[ "$backup_status" -eq 0 ] || fail_closed
[ "$encryption_status" -eq 0 ] || fail_closed
mv "$encrypted_stage" "$work_dir/$backup_name.tar.enc"
(
    cd "$work_dir"
    sha256sum "$backup_name.tar.enc" >"$backup_name.tar.enc.sha256"
)

mv "$work_dir/$backup_name.tar.enc.sha256" "$BACKUP_ROOT/$backup_name.tar.enc.sha256"
mv "$work_dir/$backup_name.tar.enc" "$BACKUP_ROOT/$backup_name.tar.enc"

find "$BACKUP_ROOT" -type f \
    \( -name 'base-*.tar.enc' -o -name 'base-*.tar.enc.sha256' \) \
    -mtime "+$PITR_RETENTION_DAYS" -delete
