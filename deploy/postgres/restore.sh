#!/bin/sh
set -eu

fail_closed() {
    printf '%s\n' "PostgreSQL restore remains live locked" >&2
    exit 78
}

: "${ENCRYPTED_BASE_BACKUP:?encrypted base backup is required}"
: "${ENCRYPTED_BASE_BACKUP_SHA256_FILE:=$ENCRYPTED_BASE_BACKUP.sha256}"
: "${BACKUP_ENCRYPTION_PASSPHRASE_FILE:?passphrase file is required}"
: "${RESTORE_ROOT:?restore root is required}"
: "${RESTORE_CONTROL_DIR:?restore control directory is required}"
: "${TARGET_RECOVERY_TIME:?target recovery time is required}"
: "${WAL_ARCHIVE_ROOT:?WAL archive root is required}"

[ -r "$ENCRYPTED_BASE_BACKUP" ] || fail_closed
[ -r "$ENCRYPTED_BASE_BACKUP_SHA256_FILE" ] || fail_closed
[ -r "$BACKUP_ENCRYPTION_PASSPHRASE_FILE" ] || fail_closed
case "$RESTORE_ROOT" in
    /) fail_closed ;;
    /*) ;;
    *) fail_closed ;;
esac
case "$RESTORE_CONTROL_DIR" in
    /) fail_closed ;;
    /*) ;;
    *) fail_closed ;;
esac
case "$WAL_ARCHIVE_ROOT" in
    /) fail_closed ;;
    /*) ;;
    *) fail_closed ;;
esac
case "$TARGET_RECOVERY_TIME" in
    ""|*[!0-9TtZz:+.\ -]*) fail_closed ;;
esac

umask 077
mkdir -p "$RESTORE_CONTROL_DIR"
printf '%s\n' "LIVE_LOCKED" >"$RESTORE_CONTROL_DIR/LIVE_LOCKED"

backup_dir="$(dirname "$ENCRYPTED_BASE_BACKUP")"
backup_name="$(basename "$ENCRYPTED_BASE_BACKUP")"
checksum_dir="$(dirname "$ENCRYPTED_BASE_BACKUP_SHA256_FILE")"
checksum_name="$(basename "$ENCRYPTED_BASE_BACKUP_SHA256_FILE")"
[ "$backup_dir" = "$checksum_dir" ] || fail_closed
[ "$(awk 'NF == 2 { print $2 }' "$ENCRYPTED_BASE_BACKUP_SHA256_FILE")" = "$backup_name" ] ||
    fail_closed
(
    cd "$backup_dir"
    sha256sum -c "$checksum_name"
)

mkdir -p "$RESTORE_ROOT"
[ -z "$(find "$RESTORE_ROOT" -mindepth 1 -maxdepth 1 -print -quit)" ] ||
    fail_closed

plain_archive="$(mktemp "$RESTORE_CONTROL_DIR/.restore.XXXXXX.tar")"
cleanup() {
    rm -f -- "$plain_archive"
}
trap cleanup EXIT HUP INT TERM
openssl enc -d -aes-256-cbc -pbkdf2 \
    -pass "file:$BACKUP_ENCRYPTION_PASSPHRASE_FILE" \
    -in "$ENCRYPTED_BASE_BACKUP" \
    -out "$plain_archive"
tar -C "$RESTORE_ROOT" -xf "$plain_archive"
rm -f -- "$plain_archive"

cat >>"$RESTORE_ROOT/postgresql.auto.conf" <<EOF
restore_command = '/opt/money-pipe/restore-wal.sh "%f" "%p"'
recovery_target_time = '$TARGET_RECOVERY_TIME'
recovery_target_action = 'pause'
EOF
touch "$RESTORE_ROOT/recovery.signal"

printf '%s\n' "PITR_PREPARED_NOT_STARTED; LIVE_LOCKED remains set" >&2
exit 78
