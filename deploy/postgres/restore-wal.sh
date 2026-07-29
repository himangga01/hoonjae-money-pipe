#!/bin/sh
set -eu

fail_closed() {
    printf '%s\n' "WAL restore failed closed" >&2
    exit 78
}

: "${WAL_ARCHIVE_ROOT:?WAL archive root is required}"

[ "$#" -eq 2 ] || fail_closed
wal_name="$1"
destination="$2"
case "$WAL_ARCHIVE_ROOT" in
    /) fail_closed ;;
    /*) ;;
    *) fail_closed ;;
esac
case "$destination" in
    /) fail_closed ;;
    /*) ;;
    *) fail_closed ;;
esac
case "$wal_name" in
    ""|*[!A-Za-z0-9._-]*) fail_closed ;;
esac

archive_path="$WAL_ARCHIVE_ROOT/$wal_name"
checksum_path="$archive_path.sha256"
[ -r "$archive_path" ] || fail_closed
[ -r "$checksum_path" ] || fail_closed
(
    cd "$WAL_ARCHIVE_ROOT"
    sha256sum -c "$wal_name.sha256"
)

[ ! -e "$destination" ] || fail_closed
destination_dir="$(dirname "$destination")"
[ -d "$destination_dir" ] || fail_closed
temporary_destination="$(mktemp "$destination_dir/.restore-wal.XXXXXX")"
cleanup() {
    rm -f -- "$temporary_destination"
}
trap cleanup EXIT HUP INT TERM

cp -- "$archive_path" "$temporary_destination"
chmod 0600 "$temporary_destination"
mv "$temporary_destination" "$destination"
