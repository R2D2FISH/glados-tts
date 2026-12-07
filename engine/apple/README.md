# glados on Apple silicon (preliminary)

The student TTS as a macOS command-line speaker. It runs ttsrun's pipeline through webtts's native backend:
G2P (espeak-ng core, compiled in), PhonemeNet, word melody, F0Net, TuneGRU, decoder, head + iSTFT.
F0Net and the decoder run on the **Neural Engine** through Core ML. Everything else runs in Rust on the CPU.
Nothing needs Python: the Core ML models are built in Rust from the voice's own weights (`src/mlspec.rs`) and
compiled by Core ML on first use, then cached in `~/Library/Caches/glados/`.

## Build (on the Mac)

Needs Rust (rustup) and Xcode's command-line tools (`xcode-select --install`, for clang/ar).
The source tree it reads: `glados-k210/{apple,webtts,g2p,ttsrun/src,ui/src}` and `espeak-ng-src` beside `glados-k210`.

    cd glados-k210/apple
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

- Verified on Linux: arm64 build (qemu) gives byte-identical audio to x86; the generated Core ML specs parse under
  Apple's protos and compute the same as the CPU nets to 1e-6 (numpy run of the spec, padded + masked).
- **Not yet run on a Mac**: Core ML (ANE) and CoreAudio paths are type-checked only.
- Not here yet: TuneGRU, melody, PhonemeNet and the head/iSTFT on ANE/Accelerate; the screen UI, glitches, voice switch.
