# Handoff: GLaDOS macOS voice (2026-11-07)

## What exists, what is verified

Pipeline (same as the K210 board and the browser build): G2P (espeak-ng) -> PhonemeNet (durations, features) -> word
melody model -> F0Net -> TuneGRU (snaps pitch to A440 12-TET, deliberately) -> decoder (conv chain) -> head + iSTFT
-> 24 kHz audio. F0Net and the decoder are plain chains of 1x1 convs, depthwise k3 convs and leaky ReLU (0.1).

Verified on Linux only:
- Rust engine, x86 and arm64 (qemu): byte-identical audio. Desktop CPU: prep 6% + render 2% of real time.
- The C API (ffi.rs) from a C program: speak, cancel mid-utterance, read until done; first audio 576 ms (CPU only).
- mlspec's .mlmodel files parse under Apple's protos (coremltools, test only) with no unknown fields, and a numpy run
  of the spec (padded to a bucket, masked) equals the CPU net to 1e-6.
- macOS target type-checks; the static library was cross-built; the Swift code was **never compiled**.

## Tasks, in order

1. **Build and install** (`./build.sh`, `./install.sh`). Fix whatever breaks. Likely suspects, from least to most certain:
   - Swift API details in `GladosAudioUnit.swift` (written from memory of the macOS 13 API).
   - `NSExtensionPointIdentifier` `com.apple.AudioUnit` (non-UI). Apple's speech-synthesizer template may use
     `com.apple.AudioUnit-UI` with an AUViewController principal class; switch if the unit never registers.
   - Ad hoc signing of a sandboxed extension; try a real identity via SIGN_ID.
   - Linker: `rustc --print native-static-libs` said `-lSystem -lc -lm -lobjc -framework Foundation -framework CoreML`.
2. **Voices in the system**: Spoken Content lists them, the app speaks, VoiceOver can use one. Stop/cancel works.
3. **Core ML on the Neural Engine**: confirm the ANE actually runs F0Net and the decoder (Xcode Instruments' Core ML
   template, or MLComputePlan on macOS 14.4+, or `sudo powermetrics --samplers ane_power`). First-load compile time and
   cache in `~/Library/Caches/glados` (inside the extension's sandbox container for the extension).
4. **Accuracy of ANE (fp16) vs CPU (f32)**: build the CLI (`cd src/glados-k210/apple && CARGO_TARGET_DIR=~/Library/Caches/glados-voice-target cargo build --release`;
   keep build output out of this synced folder), write
   the same text with `--compute rust` and `--compute ane` (`-o a.wav`), compare. Also `--compute cpu` / `gpu` (Core
   ML's). F0Net in fp16 may drift a few cents; if audible or large, keep F0Net on CPU and only the decoder on ANE.
   Leave A/B WAVs for the owner.
5. **Timing**: `-v` per-piece prep/render split per compute setting; first-audio latency in the extension (screen
   readers want ~100 ms).

## Optimization ideas (measure first)

- First-audio latency: the first piece can be ~140 tokens; make the first piece of each request short (split at the
  first clause), then normal-size pieces. Pre-warm Core ML at extension load (one dummy prediction per bucket used).
- Head + iSTFT (render, CPU): vDSP FFT and BLAS/BNNS from Accelerate (AMX), or the head projection (384 -> 1028 per
  half-frame, int8 weights) as a 1x1 conv on the ANE.
- Fewer/more T buckets (`mlspec::BUCKETS`); the ANE compiles per shape.
- An ML Program (MIL) spec instead of NeuralNetwork, if the ANE placement is poor.
- Melody model / TuneGRU / PhonemeNet are CPU Rust; small, but check their share in `-v` prep time.

Not wanted: Python in the runtime, coremltools at runtime, network access at runtime.
