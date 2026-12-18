#!/bin/sh
# security_rebuild_check.sh <image-reference>
#
# Read-only: simulates `apt-get upgrade` inside the given image and counts the
# pending Debian package upgrades (lines starting with "Inst "). Nothing is
# installed and the image is not modified.
#
# Output: last line is "pending=N". Exit 0 on success, 2 if docker or apt-get
# itself failed (a failure must never be read as "0 pending").
#
# Scope: Debian packages only (D-07). Python packages from requirements.txt
# are not covered.

if [ $# -ne 1 ] || [ -z "$1" ]; then
    echo "usage: $0 <image-reference>" >&2
    exit 2
fi

image="$1"

out=$(docker run --rm --user root --entrypoint sh "$image" -c \
    'apt-get update -qq >/dev/null && apt-get -s upgrade') || {
    echo "security_rebuild_check: docker or apt-get failed for $image" >&2
    exit 2
}

pending=$(printf '%s\n' "$out" | grep -c '^Inst ')
printf '%s\n' "$out" | grep '^Inst ' || true
echo "pending=$pending"
exit 0
