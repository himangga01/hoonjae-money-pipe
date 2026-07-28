#!/bin/sh
set -eu

fail_closed() {
    printf '%s\n' "PostgreSQL restore remains live locked" >&2
    exit 78
}

: "${ENCRYPTED_BASE_BACKUP:?encrypted base backup is required}"
: "${BACKUP_ENCRYPTION_PASSPHRASE_FILE:?passphrase file is required}"
: "${RESTORE_ROOT:?restore root is required}"
: "${RESTORE_CONTROL_DIR:?restore control directory is required}"
: "${TARGET_RECOVERY_TIME:?target recovery time is required}"

[ -r "$ENCRYPTED_BASE_BACKUP" ] || fail_closed
[ -r "$BACKUP_ENCRYPTION_PASSPHRASE_FILE" ] || fail_closed
case "$RESTORE_ROOT" in
    /*) ;;
    *) fail_closed ;;
esac

umask 077
mkdir -p "$RESTORE_CONTROL_DIR"
printf '%s\n' "LIVE_LOCKED" >"$RESTORE_CONTROL_DIR/LIVE_LOCKED"
[ ! -e "$RESTORE_ROOT/PG_VERSION" ] || fail_closed
mkdir -p "$RESTORE_ROOT"

openssl enc -d -aes-256-cbc -pbkdf2 \
    -pass "file:$BACKUP_ENCRYPTION_PASSPHRASE_FILE" \
    -in "$ENCRYPTED_BASE_BACKUP" |
    tar -C "$RESTORE_ROOT" -xf -

money-pipe recovery apply-tombstones \
    --catalog "$RESTORE_CONTROL_DIR/tombstone-catalog.json" \
    --database-root "$RESTORE_ROOT"
money-pipe recovery verify-audit \
    --anchor "$RESTORE_CONTROL_DIR/worm-anchor.json" \
    --database-root "$RESTORE_ROOT"
money-pipe recovery reconcile-gate \
    --read-only \
    --database-root "$RESTORE_ROOT"

exec /opt/money-pipe/verify-restore.sh
