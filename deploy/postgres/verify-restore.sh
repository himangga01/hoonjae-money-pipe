#!/bin/sh
set -eu

fail_gap() {
    printf '%s\n' "AUDIT_GAP" >"$RESTORE_CONTROL_DIR/AUDIT_GAP"
    printf '%s\n' "restore audit integrity mismatch; live remains locked" >&2
    exit 78
}

: "${RESTORE_CONTROL_DIR:?restore control directory is required}"
: "${EXPECTED_AUDIT_HEAD_FILE:?expected audit head is required}"
: "${RESTORED_AUDIT_HEAD_FILE:?restored audit head is required}"
: "${EXPECTED_TOMBSTONE_HEAD_FILE:?expected tombstone head is required}"
: "${RESTORED_TOMBSTONE_HEAD_FILE:?restored tombstone head is required}"

[ -f "$RESTORE_CONTROL_DIR/LIVE_LOCKED" ] || fail_gap
[ -r "$EXPECTED_AUDIT_HEAD_FILE" ] || fail_gap
[ -r "$RESTORED_AUDIT_HEAD_FILE" ] || fail_gap
[ -r "$EXPECTED_TOMBSTONE_HEAD_FILE" ] || fail_gap
[ -r "$RESTORED_TOMBSTONE_HEAD_FILE" ] || fail_gap
cmp -s "$EXPECTED_AUDIT_HEAD_FILE" "$RESTORED_AUDIT_HEAD_FILE" || fail_gap
cmp -s "$EXPECTED_TOMBSTONE_HEAD_FILE" "$RESTORED_TOMBSTONE_HEAD_FILE" || fail_gap

printf '%s\n' "PITR_VERIFICATION_SCAFFOLD_NOT_RUN; LIVE_LOCKED remains set" >&2
exit 78
