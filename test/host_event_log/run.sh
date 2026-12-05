#!/bin/sh
set -eu

cd "$(dirname "$0")/../.."
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

truncate -s 7M "$scratch/blank.img" "$scratch/log.img"
mkfs.fat -F 12 -S 512 -s 8 -n DAVINCILOG "$scratch/log.img"
dd if=/dev/urandom of="$scratch/reserved.img" bs=1048576 count=1 status=none
for fault in after-erase half-programmed; do
    cat "$scratch/log.img" "$scratch/reserved.img" > "$scratch/$fault.img"
done
cc -Ilib/FatFs/src -c lib/FatFs/src/ff.c -o "$scratch/ff.o"
c++ -std=c++11 -Wall -Wextra -Werror \
    -Itest/host_event_log -Isrc -Ilib/FatFs/src -Ilib/EventLogFiles/src \
    src/EventLog.cpp lib/EventLogFiles/src/EventLogFiles.cpp \
    test/host_event_log/check.cpp "$scratch/ff.o" -o "$scratch/check"
"$scratch/check" "$scratch/blank.img" "$scratch/log.img"
fsck.fat -vn "$scratch/log.img"
for fault in after-erase half-programmed; do
    "$scratch/check" "$scratch/blank.img" "$scratch/$fault.img" "--$fault"
    dd if="$scratch/$fault.img" of="$scratch/reserved-after.img" bs=1048576 skip=7 status=none
    cmp "$scratch/reserved.img" "$scratch/reserved-after.img"
    # In-place FAT12 updates can require repair after a power cut.
    if fsck.fat -vn "$scratch/$fault.img"; then
        echo "$fault image remained readable"
    else
        echo "$fault image needs repair"
    fi
done

truncate -s 7M "$scratch/retention.img" "$scratch/unknown.img"
mkfs.fat -F 12 -S 512 -s 8 -n DAVINCILOG "$scratch/retention.img"
mkfs.fat -F 12 -S 512 -s 8 -n UNKNOWN "$scratch/unknown.img"
c++ -std=c++11 -Wall -Wextra -Werror -Ilib/FatFs/src -Ilib/EventLogFiles/src \
    lib/EventLogFiles/src/EventLogFiles.cpp test/host_event_log/check_retention.cpp \
    "$scratch/ff.o" -o "$scratch/check-retention"
"$scratch/check-retention" "$scratch/retention.img" "$scratch/unknown.img"
fsck.fat -vn "$scratch/retention.img"
