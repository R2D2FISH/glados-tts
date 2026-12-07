#!/bin/sh
# The device's espeak core + freestanding libc, built for the host as a shared library (only libc.h's headers, no
# system libc) so tools/k210/g2p_check.py can test exactly the code the K210 runs against stock phonemizer.
#   ESPEAK_SRC=../../../third_party/espeak-ng ./build_host.sh OUT.so
set -e
here=$(cd "$(dirname "$0")" && pwd)
src=${ESPEAK_SRC:-$here/../../../third_party/espeak-ng}/src
out=${1:-/dev/shm/libg2p_host.so}
. "$here/sources.sh"
clang -shared -fPIC -O2 -w -nostdlibinc -ffreestanding -fno-builtin -fno-stack-protector -nostdlib \
    -I"$here/include" -I"$here" -I"$src/libespeak-ng" -I"$src/include" -I"$src/ucd-tools/src/include" \
    $(for f in $ESPEAK_CORE; do echo "$src/libespeak-ng/$f.c"; done) $(for f in $UCD; do echo "$src/ucd-tools/src/$f.c"; done) \
    "$here/libc.c" "$here/stubs.c" "$here/g2p.c" "$here/frontend.c" "$here/re.c" "$here/normalize.c" "$here/split.c" -o "$out"
echo "$out"
