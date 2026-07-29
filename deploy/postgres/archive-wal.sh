#!/bin/sh
set -eu

fail_closed() {
    printf '%s\n' "WAL archival failed closed" >&2
    exit 78
}

: "${WAL_ARCHIVE_ROOT:?WAL archive root is required}"

[ "$#" -eq 2 ] || fail_closed
source_path="$1"
wal_name="$2"
[ -r "$source_path" ] || fail_closed
case "$WAL_ARCHIVE_ROOT" in
    /) fail_closed ;;
    /*) ;;
    *) fail_closed ;;
esac
case "$wal_name" in
    ""|*[!A-Za-z0-9._-]*) fail_closed ;;
esac

umask 077
mkdir -p "$WAL_ARCHIVE_ROOT"
archive_path="$WAL_ARCHIVE_ROOT/$wal_name"
checksum_path="$archive_path.sha256"

if [ -e "$archive_path" ]; then
    [ -r "$checksum_path" ] || fail_closed
    (
        cd "$WAL_ARCHIVE_ROOT"
        sha256sum -c "$wal_name.sha256"
    )
    cmp -s "$source_path" "$archive_path" || fail_closed
    exit 0
fi

temporary_wal="$(mktemp "$WAL_ARCHIVE_ROOT/.archive.XXXXXX")"
temporary_checksum="$(mktemp "$WAL_ARCHIVE_ROOT/.checksum.XXXXXX")"
cleanup() {
    rm -f -- "$temporary_wal" "$temporary_checksum"
}
trap cleanup EXIT HUP INT TERM

cp -- "$source_path" "$temporary_wal"
checksum_output="$(sha256sum "$temporary_wal")"
wal_hash="${checksum_output%% *}"
case "$wal_hash" in
    *[!0-9a-f]*|"") fail_closed ;;
esac
[ "${#wal_hash}" -eq 64 ] || fail_closed
printf '%s  %s\n' "$wal_hash" "$wal_name" >"$temporary_checksum"

if ! ln "$temporary_wal" "$archive_path"; then
    [ -r "$checksum_path" ] || fail_closed
    cmp -s "$source_path" "$archive_path" || fail_closed
    exit 0
fi
ln "$temporary_checksum" "$checksum_path" || fail_closed
