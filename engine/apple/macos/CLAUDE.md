# Claude on the Mac: start here

You are on an Apple-silicon Mac (an M5 MacBook), helping finish a macOS system voice for a small GLaDOS TTS model.
The model and code were built on the owner's Linux desktop by another Claude session, which cannot run macOS. Your
job is to build it, make it work, and measure and optimize on the real hardware. Read HANDOFF.md for the task list.

## The folder

- `App/` container app (SwiftUI): registers the voices, Speak button.
- `Extension/` the speech-synthesizer audio unit (`AVSpeechSynthesisProviderAudioUnit`, type `ausp`), `glados.h` = the Rust C API.
- `rust/libglados_apple.a` the Rust voice, prebuilt (cross-compiled on Linux, never yet run on a Mac).
- `voice.bin` the model weights bundle (WTB1, ~10 MB).
- `src/glados-k210/apple` the Rust crate: `ffi.rs` (C API, worker thread), `coreml.rs` (Core ML via raw objc_msgSend),
  `mlspec.rs` (writes the .mlmodel protobuf by hand), `main.rs` (the `glados` CLI), `audio.rs` (CoreAudio for the CLI).
- `src/glados-k210/webtts` the engine (shared with the browser build); `ttsrun/src/{phon,pitch,maps}.rs` are the K210
  firmware's own modules; `g2p` = espeak-ng's core compiled in (C, GPL-3.0).
- `build.sh` / `install.sh`: no Xcode project; swiftc + codesign. `REBUILD_RUST=1 ./build.sh` rebuilds the library.

## Rules from the owner

- The runtime stays **pure Rust (+ the Swift shell)**: no Python, no coremltools, no third-party runtime dependencies.
  Core ML models are generated in Rust from voice.bin. (Throwaway analysis scripts are fine; don't ship them.)
- New audio paths start **quiet (-30 dB)**. Don't play anything loud.
- The owner judges sound by ear (in-ear monitors); a metric is not a verdict. When a change could alter the sound,
  write WAVs for an A/B instead of declaring it fine.
- Don't change system settings other than installing this app, and don't commit/push anything anywhere.
- Lean token use. Say plainly when something doesn't work.

## Reporting back

This folder syncs back to the owner's machine (or gets copied back). Write what you did and found to **RESULTS.md**
(dated entries: what works, numbers, files you changed and why, open problems). The Linux side regenerates this folder
from its own sources, so every source change must be listed in RESULTS.md to be merged there.
