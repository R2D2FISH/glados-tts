# glados on Apple silicon (preliminary)

The student TTS as a macOS command-line speaker. It runs ttsrun's pipeline through webtts's native backend:
G2P (espeak-ng core, compiled in), PhonemeNet, word melody, F0Net, TuneGRU, decoder, head + iSTFT.
F0Net and the decoder run on the **Neural Engine** through Core ML. Everything else runs in Rust on the CPU.
Nothing needs Python: the Core ML models are built in Rust from the voice's own weights (`src/mlspec.rs`) and
compiled by Core ML on first use, then cached in `~/Library/Caches/glados/`.

## Build (on the Mac)

Needs Rust (rustup) and Xcode's command-line tools (`xcode-select --install`, for clang/ar).
The source tree it reads: `engine/{apple,webtts,g2p,ttsrun/src,ui/src}` and `third_party/espeak-ng` (the submodule).

    cd engine/apple
    cargo build --release                                  # target/aarch64-apple-darwin/release/glados
    GLADOS_VOICE=$PWD/voice.bin cargo build --release      # or: the voice compiled into the binary (~16 MB)

## Run

    ./target/aarch64-apple-darwin/release/glados -v "Hello, and again, welcome to the Aperture Science computer-aided enrichment center."
    glados -p announcer -f book.txt          # a text file, one paragraph per line
    glados -o out.wav "..."                  # to a file
    glados --compute rust "..."              # no Core ML: all on the CPU (compare speed / sound)

Playback starts at **-30 dB** (`--gain 0` for full level). The first run compiles the Core ML models (a few seconds);
later runs load them from the cache. `-v` prints per-piece timings.

`voice.bin` is the native voice bundle (WTB1: tts_export card files + web_export's WF0Pc/WF0Lc/WDEC/MELO).

## Status

- **Run on two Macs** (2026-11-07): an M5 MacBook (macOS 26.6) and an M1 (macOS 27.2). The CLI and the system voice
  build, install and speak. The decoder runs entirely on the Neural Engine (82 of 82 layers). F0Net runs on Core ML's
  CPU: in fp16 its outputs move enough for TuneGRU's 12-TET snap to pick other notes. Measurements:
  `docs/BENCHMARKS.md`.
- Accuracy: Neural Engine vs the Rust CPU path, 40.8-41.0 dB SNR (the decoder in fp16); Core ML CPU vs Rust, 63.5 dB.
- The first use after install compiles one Core ML model per decoder length bucket (12). That takes 0.1-0.2 s each on
  the M5 and seconds to minutes on the M1. It runs in the background, and lines whose shape isn't compiled yet run on
  the Rust CPU path meanwhile.
- Verified on Linux: the arm64 build (qemu) gives byte-identical audio to x86.
- Not here yet: TuneGRU, melody, PhonemeNet and the head/iSTFT on the ANE or Accelerate; the screen UI, glitches,
  voice switch.
