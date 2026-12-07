#!/bin/sh
# Assembles the self-contained Mac folder (DEST, e.g. a synced folder) from the source trees:
# the Swift project, the prebuilt Rust library (cross-built here for aarch64-apple-darwin), the voice, and the Rust
# sources needed to rebuild it on the Mac.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
K=$(cd "$HERE/../.." && pwd)          # glados-k210
E=$(cd "$K/../third_party/espeak-ng" && pwd)
DEST=${1:?usage: export.sh DEST}
export PATH=$HOME/.cargo/bin:$PATH

# the macOS static library: no linker needed for a staticlib (webtts's browser cdylib gets a no-op linker; unused)
(cd "$K/apple" && CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER=true cargo +stable rustc --release --lib --crate-type staticlib -q)

# the Mac side reports in RESULTS.md: refuse to overwrite its edits before they are merged here
if [ -f "$DEST/RESULTS.md" ] && [ -f "$DEST/.exported" ] && [ "$DEST/RESULTS.md" -nt "$DEST/.exported" ] && [ -z "${FORCE:-}" ]; then
    echo "$DEST/RESULTS.md is newer than the last export: merge the Mac's changes first (FORCE=1 to overwrite)"; exit 1
fi
copy() { # copy SRC_PARENT NAME DEST_PARENT (tar, excluding build output)
    rm -rf "$3/$2"; mkdir -p "$3"
    tar -C "$1" --exclude target --exclude voice.bin --exclude macos -cf - "$2" | tar -C "$3" -xf -
}
mkdir -p "$DEST/rust" "$DEST/src"
copy "$HERE" App "$DEST"; copy "$HERE" Extension "$DEST"
cp "$HERE/build.sh" "$HERE/install.sh" "$HERE/README.md" "$HERE/CLAUDE.md" "$HERE/HANDOFF.md" "$DEST/"
cp "$K/apple/voice.bin" "$DEST/"
cp "$K/apple/target/aarch64-apple-darwin/release/libglados_apple.a" "$DEST/rust/"
S="$DEST/src/glados-k210"
for d in apple webtts g2p; do copy "$K" $d "$S"; done
mkdir -p "$S/ttsrun/src" "$S/ui/src"
cp "$K/ttsrun/src/maps.rs" "$K/ttsrun/src/phon.rs" "$K/ttsrun/src/pitch.rs" "$S/ttsrun/src/"
cp "$K/ui/src/reveal.rs" "$S/ui/src/"
cp "$K/apple/voice.bin" "$S/apple/"
for d in libespeak-ng ucd-tools include; do copy "$E/src" $d "$DEST/src/espeak-ng-src/src"; done
[ -f "$E/COPYING" ] && cp "$E/COPYING" "$DEST/src/espeak-ng-src/"
touch "$DEST/.exported"
du -sh "$DEST"
