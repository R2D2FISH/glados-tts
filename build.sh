#!/usr/bin/env bash
# Build the GLaDOS TTS host programs (the Wyoming server and the bench) for this machine.
#
#   ./build.sh [options]
#     --cpu native|portable|NAME  code generation: native (default) = this machine's CPU (-C target-cpu=native: the
#                                 binary may not run on older CPUs); portable = the architecture's baseline (runs on
#                                 any machine of the arch); NAME = a rustc CPU name (x86-64-v3, neoverse-n1, ...)
#     --target TRIPLE             a Rust target triple (default: this machine's)
#     --pgo                       profile-guided optimization: an instrumented build runs the bench, then the
#                                 final build uses the profile (needs llvm-profdata: rustup component add llvm-tools)
#     --no-embed                  do not compile the voice into the binary (it then reads voice.bin beside itself,
#                                 or --voice)
#     --golden                    (re)make the conformance reference: a portable build with the portable kernels
#                                 renders the bench set into OUT/golden (do this once, before optimizing)
#     --bench                     run the bench after building (against OUT/golden when present)
#     --out DIR                   where the binaries go (default dist)
#     -h, --help
#
# Hooks (for optimizing on a particular machine; optimize/PROMPT.md):
#   optimize/local/build.env      sourced if present (gitignored, per machine). It may set:
#       EXTRA_RUSTFLAGS           more rustc flags (e.g. "-C target-feature=+avx512f")
#       CARGO_FEATURES            cargo features of engine/wyoming to enable
#       CPU                       the default for --cpu
#       PGO=1                     always do --pgo
#       GLADOS_KERNEL             the kernel set the binaries use at run time (engine/webtts/src/kern.rs)
#   engine/webtts/src/kern.rs     the hot inner loops, with per-instruction-set versions picked at run time
#   GLADOS_TARGET_DIR             cargo's build directory (default ./target)
#
# Needs: a Rust toolchain (rustup.rs), clang (the G2P's espeak-ng core is C), git (the espeak-ng submodule).
set -euo pipefail
ROOT=$(cd "$(dirname "$0")" && pwd)
cd "$ROOT"

usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

CPU=native; TARGET=; PGO=0; EMBED=1; GOLDEN=0; BENCH=0; OUT=dist
EXTRA_RUSTFLAGS=; CARGO_FEATURES=
HOOKS=optimize/local/build.env
# shellcheck disable=SC1090
[ -f "$HOOKS" ] && { echo "build.sh: hooks from $HOOKS"; . "./$HOOKS"; }
while [ $# -gt 0 ]; do
    case "$1" in
        --cpu) CPU=$2; shift ;;
        --target) TARGET=$2; shift ;;
        --pgo) PGO=1 ;;
        --no-embed) EMBED=0 ;;
        --golden) GOLDEN=1 ;;
        --bench) BENCH=1 ;;
        --out) OUT=$2; shift ;;
        -h|--help) usage ;;
        *) echo "build.sh: unknown option $1" >&2; usage 2 ;;
    esac
    shift
done

need() { command -v "$1" >/dev/null || { echo "build.sh: $1 not found ($2)" >&2; exit 1; }; }
need cargo "install Rust: https://rustup.rs"
need rustc "install Rust: https://rustup.rs"
need clang "install clang (apt install clang / dnf install clang / xcode-select --install)"
if [ ! -f third_party/espeak-ng/src/libespeak-ng/translate.c ]; then
    need git "or put espeak-ng 1.52.0's source in third_party/espeak-ng"
    echo "build.sh: fetching the espeak-ng submodule"
    git submodule update --init --depth 1 third_party/espeak-ng
fi

HOST=$(rustc -vV | sed -n 's/^host: //p')
TARGET=${TARGET:-$HOST}
mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd)
TDIR=${GLADOS_TARGET_DIR:-$ROOT/target}
MANIFEST=engine/wyoming/Cargo.toml
VOICE=$ROOT/voice/glados.bin
[ -f "$VOICE" ] || { echo "build.sh: no $VOICE" >&2; exit 1; }

cpu_flags() {
    case "$1" in
        portable) echo "" ;;
        *) echo "-C target-cpu=$1" ;;
    esac
}

# cargo_build FLAVOR RUSTFLAGS [embed]: builds into $TDIR/FLAVOR, prints the release directory
cargo_build() {
    local flavor=$1 flags=$2 embed=$3
    local env=(RUSTFLAGS="$flags" CARGO_TARGET_DIR="$TDIR/$flavor")
    [ "$embed" = 1 ] && env+=(GLADOS_VOICE="$VOICE")
    local feat=()
    [ -n "$CARGO_FEATURES" ] && feat=(--features "$CARGO_FEATURES")
    echo "build.sh: [$flavor] RUSTFLAGS='$flags' target $TARGET${CARGO_FEATURES:+ features $CARGO_FEATURES}" >&2
    env "${env[@]}" cargo build --release --locked --manifest-path "$MANIFEST" --target "$TARGET" "${feat[@]}" >&2
    echo "$TDIR/$flavor/$TARGET/release"
}

runnable() { [ "$TARGET" = "$HOST" ]; }

if [ "$GOLDEN" = 1 ]; then
    runnable || { echo "build.sh: --golden needs a native build (target $TARGET is not this machine)" >&2; exit 1; }
    rel=$(cargo_build golden "" 0)
    rm -rf "$OUT/golden"
    GLADOS_KERNEL=portable "$rel/glados-bench" --voice "$VOICE" --reps 1 --write-golden "$OUT/golden" >/dev/null
    echo "build.sh: golden reference in $OUT/golden ($(ls "$OUT/golden" | wc -l) lines)"
fi

FLAGS="$(cpu_flags "$CPU") $EXTRA_RUSTFLAGS"
FLAGS=$(echo "$FLAGS" | xargs)
FLAVOR=$(echo "$CPU" | tr -c 'A-Za-z0-9_.\n-' '_')
if [ "$PGO" = 1 ]; then
    runnable || { echo "build.sh: --pgo needs a native build" >&2; exit 1; }
    PROFDATA=$(command -v llvm-profdata || true)
    [ -n "$PROFDATA" ] || PROFDATA=$(rustc --print sysroot)/lib/rustlib/$HOST/bin/llvm-profdata
    [ -x "$PROFDATA" ] || { echo "build.sh: --pgo needs llvm-profdata (rustup component add llvm-tools)" >&2; exit 1; }
    PROF=$TDIR/pgo-$FLAVOR
    rm -rf "$PROF"; mkdir -p "$PROF"
    rel=$(cargo_build "$FLAVOR-pgo-gen" "$FLAGS -C profile-generate=$PROF" "$EMBED") # same code as the final build
    echo "build.sh: training the profile (bench set)" >&2
    "$rel/glados-bench" --voice "$VOICE" --reps 1 >/dev/null
    "$PROFDATA" merge -o "$PROF/merged.profdata" "$PROF"/*.profraw
    FLAGS="$FLAGS -C profile-use=$PROF/merged.profdata"
    FLAVOR=$FLAVOR-pgo
fi
rel=$(cargo_build "$FLAVOR" "$FLAGS" "$EMBED")
for b in glados-wyoming glados-bench; do
    cp "$rel/$b" "$OUT/$b"
done
[ "$EMBED" = 0 ] && cp "$VOICE" "$OUT/voice.bin"
{
    echo "built $(date -u +%Y-%m-%dT%H:%M:%SZ) from $(git rev-parse --short HEAD 2>/dev/null || echo unknown)$(git diff --quiet 2>/dev/null || echo ' (modified)')"
    echo "target $TARGET, cpu $CPU, pgo $PGO, voice embedded $EMBED"
    echo "RUSTFLAGS: $FLAGS"
    [ -n "$CARGO_FEATURES" ] && echo "features: $CARGO_FEATURES"
    [ -f "$HOOKS" ] && echo "hooks: $HOOKS"
} > "$OUT/BUILD.txt"
echo "build.sh: $OUT/glados-wyoming ($(du -h "$OUT/glados-wyoming" | cut -f1))"

if [ "$BENCH" = 1 ]; then
    runnable || { echo "build.sh: --bench needs a native build" >&2; exit 1; }
    args=(--voice "$VOICE")
    [ -d "$OUT/golden" ] && args+=(--golden "$OUT/golden")
    "$OUT/glados-bench" "${args[@]}"
fi
