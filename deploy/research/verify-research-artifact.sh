#!/bin/sh
set -eu

fail_closed() {
    printf '%s\n' "research artifact verification failed; worker remains stopped" >&2
    exit 78
}

require_readable_file() {
    [ -f "$1" ] && [ -r "$1" ] || fail_closed
}

: "${MONEY_PIPE_RESEARCH_ARTIFACT_PATH:?artifact path is required}"
: "${MONEY_PIPE_RESEARCH_ARTIFACT_DIGEST_FILE:?artifact digest file is required}"
: "${MONEY_PIPE_RESEARCH_ARTIFACT_SIGNATURE_FILE:?artifact signature file is required}"
: "${MONEY_PIPE_RESEARCH_ARTIFACT_TRUST_FILE:?artifact trust file is required}"

require_readable_file "$MONEY_PIPE_RESEARCH_ARTIFACT_PATH"
require_readable_file "$MONEY_PIPE_RESEARCH_ARTIFACT_DIGEST_FILE"
require_readable_file "$MONEY_PIPE_RESEARCH_ARTIFACT_SIGNATURE_FILE"
require_readable_file "$MONEY_PIPE_RESEARCH_ARTIFACT_TRUST_FILE"
command -v sha256sum >/dev/null 2>&1 || fail_closed
command -v openssl >/dev/null 2>&1 || fail_closed

expected_digest="$(tr -d '\r\n' < "$MONEY_PIPE_RESEARCH_ARTIFACT_DIGEST_FILE")"
digest_value="${expected_digest#sha256:}"
[ "$digest_value" != "$expected_digest" ] || fail_closed
[ "${#digest_value}" -eq 64 ] || fail_closed
case "$digest_value" in
    *[!0-9a-f]*) fail_closed ;;
esac

actual_digest="sha256:$(sha256sum "$MONEY_PIPE_RESEARCH_ARTIFACT_PATH" | awk '{print $1}')"
[ "$actual_digest" = "$expected_digest" ] || fail_closed

openssl dgst -sha256 -verify "$MONEY_PIPE_RESEARCH_ARTIFACT_TRUST_FILE" \
    -signature "$MONEY_PIPE_RESEARCH_ARTIFACT_SIGNATURE_FILE" \
    "$MONEY_PIPE_RESEARCH_ARTIFACT_PATH" >/dev/null 2>&1 || fail_closed

[ "$#" -gt 0 ] || fail_closed
exec "$@"
