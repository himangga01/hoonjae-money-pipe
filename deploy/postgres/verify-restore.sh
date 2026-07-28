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
: "${FAILURE_AT:?failure timestamp is required}"
: "${LATEST_RECOVERABLE_AT:?latest recovery timestamp is required}"
: "${RESTORE_STARTED_AT:?restore start timestamp is required}"

[ -f "$RESTORE_CONTROL_DIR/LIVE_LOCKED" ] || fail_gap
cmp -s "$EXPECTED_AUDIT_HEAD_FILE" "$RESTORED_AUDIT_HEAD_FILE" || fail_gap
cmp -s "$EXPECTED_TOMBSTONE_HEAD_FILE" "$RESTORED_TOMBSTONE_HEAD_FILE" || fail_gap

money-pipe recovery measure-drill \
    --failure-at "$FAILURE_AT" \
    --latest-recoverable-at "$LATEST_RECOVERABLE_AT" \
    --restore-started-at "$RESTORE_STARTED_AT" \
    --restore-completed-at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    --require-rpo-seconds 300 \
    --require-rto-seconds 3600 \
    --keep-live-locked
