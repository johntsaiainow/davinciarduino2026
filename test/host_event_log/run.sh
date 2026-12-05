#!/bin/sh
set -eu

cd "$(dirname "$0")/../.."
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

truncate -s 7M "$scratch/blank.img" "$scratch/log.img"
mkfs.fat -F 12 -S 512 -s 8 -n DAVINCILOG "$scratch/log.img"
cc -Ilib/FatFs/src -c lib/FatFs/src/ff.c -o "$scratch/ff.o"
c++ -std=c++11 -Wall -Wextra -Werror \
    -Itest/host_event_log -Isrc -Ilib/FatFs/src -Ilib/EventLogFiles/src \
    src/EventLog.cpp lib/EventLogFiles/src/EventLogFiles.cpp \
    test/host_event_log/check.cpp "$scratch/ff.o" -o "$scratch/check"
"$scratch/check" "$scratch/blank.img" "$scratch/log.img"
fsck.fat -vn "$scratch/log.img"
