#!/usr/bin/env bash
# Optimize the GLaDOS TTS for this machine with a coding agent, end to end.
#
#   ./optimize.sh [--agent claude|none] [--headless]
#     --agent claude   start Claude Code on optimize/PROMPT.md (default when `claude` is installed)
#     --agent none     only prepare (golden reference, baseline numbers), then print how to hand the prompt to another
#                      agent
#     --headless       run Claude Code non-interactively (claude -p) with a fixed tool allowlist instead of an
#                      interactive session
#
# Either way it first builds the conformance reference and the baseline, so the agent starts from measured numbers.
# Everything it writes stays in optimize/local/ (gitignored) and dist/.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")" && pwd)
cd "$ROOT"

AGENT=; HEADLESS=0
while [ $# -gt 0 ]; do
    case "$1" in
        --agent) AGENT=$2; shift ;;
        --headless) HEADLESS=1 ;;
        -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "optimize.sh: unknown option $1" >&2; exit 2 ;;
    esac
    shift
done
if [ -z "$AGENT" ]; then
    if command -v claude >/dev/null; then AGENT=claude; else AGENT=none; fi
fi

mkdir -p optimize/local
LOG=optimize/local/baseline.txt
{
    echo "# baseline, $(date -u +%Y-%m-%dT%H:%M:%SZ), commit $(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
    uname -a
    (lscpu 2>/dev/null || sysctl -n machdep.cpu.brand_string 2>/dev/null) | head -20
} > "$LOG"
echo "optimize.sh: conformance reference and baseline (a few minutes)"
nice ./build.sh --golden --cpu portable >/dev/null
nice dist/glados-bench --golden dist/golden --reps 5 --json > optimize/local/baseline-portable.json
nice ./build.sh --cpu native >/dev/null
nice dist/glados-bench --golden dist/golden --reps 5 --json > optimize/local/baseline-native.json
for f in portable native; do
    echo "$f: $(cat optimize/local/baseline-$f.json)" >> "$LOG"
done
echo "optimize.sh: baseline in $LOG"
python3 - <<'EOF' 2>/dev/null || true
import json
for f in ("portable", "native"):
    j = json.load(open(f"optimize/local/baseline-{f}.json"))
    print(f"  {f:8s} {j['rt_percent']:.2f}% of real time, first piece {j['first_piece_ms_median']:.0f} ms, kernel {j['kernel']}")
EOF

PROMPT="Read optimize/PROMPT.md and carry it out on this machine. The golden reference (dist/golden) and baseline numbers (optimize/local/baseline*.{txt,json}) are already made."
case "$AGENT" in
    claude)
        if [ "$HEADLESS" = 1 ]; then
            exec claude -p "$PROMPT" \
                --permission-mode acceptEdits \
                --allowedTools "Read" "Edit" "Write" "Glob" "Grep" \
                    "Bash(./build.sh:*)" "Bash(nice:*)" "Bash(dist/glados-bench:*)" "Bash(dist/glados-wyoming:*)" \
                    "Bash(cargo:*)" "Bash(rustc:*)" "Bash(git diff:*)" "Bash(git status:*)" "Bash(git checkout -- :*)" \
                    "Bash(lscpu:*)" "Bash(cat /proc/cpuinfo:*)" "Bash(perf:*)" "Bash(python3:*)" "Bash(pip install wyoming:*)"
        else
            exec claude "$PROMPT"
        fi
        ;;
    none)
        cat <<EOF

Prepared. To optimize with your coding agent, start it in this directory and give it this instruction:

  $PROMPT

(Any agent that can read files, edit code and run shell commands will do.)
EOF
        ;;
    *) echo "optimize.sh: unknown agent $AGENT" >&2; exit 2 ;;
esac
