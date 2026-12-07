# Optimize the GLaDOS TTS for this machine

You are a coding agent working in a clone of the glados-tts repository. Your job is to make the Wyoming TTS server
(`engine/wyoming`, built by `./build.sh`) as fast as you can **on this machine**, without changing the speech it produces
beyond what the conformance check allows. Work end to end: measure, change, verify, keep or revert, and finish with an
installed-ready binary and a short report. Ask the person only when you're truly blocked, for example when a tool
needs installing with root.

`./optimize.sh` has usually already run the first two steps below and put their output in `optimize/local/`. Check
there before you redo them.

## What you're optimizing

The pipeline is text → G2P (espeak-ng's core, C) → PhonemeNet → F0Net and the word melody model → TuneGRU → the
decoder (a stack of 1-D convolutions, f16 weights computed in f32) → a spectral head and iSTFT → 24 kHz audio. The bench
reports each stage as a percentage of real time. On a typical x86 desktop the decoder is about 60–70% of the total, and
nearly all of that sits in one inner loop, `axpy4` in `engine/webtts/src/kern.rs`, called from
`engine/webtts/src/native.rs`.

The numbers that matter, in order:
1. `rt_percent`: total compute as a percentage of the audio's duration. Lower is better.
2. `first_piece_ms_median`: the time before the first audio of a request can start playing.
3. Binary size and memory: only as tie-breakers.

## Ground rules

- **Conformance gate.** Every candidate build must pass `glados-bench --golden dist/golden` (min SNR ≥ 40 dB against
  the portable reference). Bit-exact (`inf`) is best. If a change costs SNR, say how much in the report. Never
  regenerate the golden reference to make a change pass. It must come from `./build.sh --golden` (portable build,
  portable kernels) at the starting commit.
- **Where you may change code:**
  - `engine/webtts/src/kern.rs`: add kernel versions (new instruction sets, blocking, unrolling, intrinsics) and
    extend `pick()`. Keep the portable version as it is: it's the reference.
  - `engine/webtts/src/native.rs`: call sites and data layout (for example repacking weights at load time) when a
    kernel needs it.
  - `optimize/local/build.env`: per-machine build hooks (`EXTRA_RUSTFLAGS`, `CPU`, `PGO=1`, `CARGO_FEATURES`,
    `GLADOS_KERNEL`). See the comment block at the top of `build.sh`.
  - `engine/wyoming/src/main.rs`: only for server-level things such as thread layout or chunk sizes, and only with
    a measurement behind the change.
- **Don't change:** `voice/` (the weights), anything under `engine/ttsrun/` (shared bit-for-bit with the K210 firmware;
  webtts includes those files), `engine/g2p/` and `third_party/`, `tools/`, or the golden reference.
- Keep every kernel version runtime-dispatched (CPU feature detection in `pick()`), so a binary built here still runs
  on a machine without the feature. `GLADOS_KERNEL` must still be able to force the portable path.
- Don't push, open pull requests, or send anything off this machine. Don't use `sudo` without asking.
- Keep CPU-heavy runs reasonable: other work may be running on this machine. Use `nice` for builds and benches.

## Procedure

1. **Survey the machine.** Record CPU model, core count, SIMD features (`lscpu` / `/proc/cpuinfo`, or
   `sysctl -a | grep machdep.cpu` on macOS), RAM, OS, and the Rust and clang versions. Note what the current kernels
   pick: the bench prints `kernel ...`.
2. **Baseline.** Run `./build.sh --golden` once, then `./build.sh --cpu portable --bench` and
   `./build.sh --cpu native --bench`. Use `dist/glados-bench --json --golden dist/golden --reps 5` for numbers you
   compare. Record them all.
3. **Free wins first:** `--cpu native` vs portable vs a named CPU, `--pgo`, and an `EXTRA_RUSTFLAGS` experiment or two
   if they make sense for this CPU. Put what wins into `optimize/local/build.env`.
4. **Profile.** If `perf` is available, run `perf record -g dist/glados-bench --reps 1`, then `perf report`. Confirm
   where the time goes before writing a kernel.
5. **Kernels.** Write a version for this machine in `kern.rs`, for example:
   - AVX-512 (`avx512f`), wider or register-blocked over output channels;
   - NEON intrinsics on aarch64 (Raspberry Pi, Apple silicon, Graviton), where the portable loop may not
     auto-vectorize well;
   - blocking over output-channel tiles so a tile of the 4 frames' accumulators stays in registers across input
     channels (this changes summation order only if you also reorder input channels; keep the order and it stays
     bit-exact);
   - repacking weights at load time in `native.rs` for better locality.

   Rebuild, run the gate and the bench, and keep a change only if `rt_percent` improves by more than about 2% (the
   bench's run-to-run noise) and the gate passes. Revert everything else.
6. **Server check.** Start `dist/glados-wyoming --uri tcp://127.0.0.1:10299` and send it one request. If Python is
   available: `pip install wyoming`, then run a synthesize with `wyoming.client.AsyncTcpClient`. Confirm that audio
   comes back for two different voices.
7. **Finish.**
   - Leave the best binary in `dist/` (`dist/BUILD.txt` records how it was built) and the winning settings in
     `optimize/local/build.env`.
   - Write `optimize/local/RESULTS.md`: the machine survey, a table of what you tried (change, rt_percent,
     first-piece ms, min SNR, kept or reverted), and the final numbers against the baseline.
   - If you changed source files, save the diff with `git diff > optimize/local/kernels.patch`. If it would help
     other machines of the same kind, say so in the report: the person may want to contribute it upstream.
   - Tell the person how to install and run it, as in the README's "Run the Wyoming server" section.
