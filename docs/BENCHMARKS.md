# Benchmarks

Speed is given as **percent of real time**: the compute time as a share of the audio's duration. At 5%, a 10 s reply
takes 0.5 s to synthesize. **First audio** is the time from a request to its first playable samples.

## Linux, x86-64: the Wyoming server (`glados-bench`)

Machine: Intel Xeon E5-1680 v2 (Ivy Bridge, 2013; AVX, no AVX2/FMA), one core per request. Bench set: 15 lines,
87.1 s of audio, cycling through the five presets; best of 3-4 passes. Measured 2026-12-13 while other jobs ran on the
machine (run-to-run spread about ±10%).

| Build | Kernel picked at run time | Real time | First audio (median) | vs reference |
|---|---|---|---|---|
| `--cpu portable` (glibc) | avx | 2.0% | 121 ms | bit-exact |
| `./build.sh` (`--cpu native`, glibc) | avx | 2.1% | 125 ms | bit-exact |

Before the AVX `Conv` kernels and the batched head (2026-12-11): 5.4% and 303 ms for the static musl release binary,
4.4% and 268 ms for the native build. `./build.sh --pgo` no longer gains anything measurable.

Where the time goes (native build): decoder 1.5%, head + iSTFT ("render") 0.31%, PhonemeNet + maps 0.13%, F0Net
0.06%, TuneGRU 0.05%, melody 0.05%, G2P 0.01%. Before the vectorized prep stages below: PhonemeNet 0.31%, melody 0.14%,
TuneGRU 0.10%, 2.4% in all and 148 ms to first audio.

PhonemeNet and TuneGRU are the board's code (`engine/ttsrun/src/phon.rs`, `pitch.rs`). On x86 and arm64 webtts runs
copies of them (`engine/webtts/src/phonx.rs`, `tunex.rs`) with the weights expanded to f32 and laid out at load so the
products run across outputs: 8 rows x 8 tokens for the convolutions, all 384 gates at once for the LSTM recurrence
(AVX or NEON). The melody model's matrices are stored transposed for the same reason. Each output adds the same terms
in the same order, so all of them are bit-exact, and `GLADOS_KERNEL=portable` still runs the board's code. On arm64
the default kernel set, `neon`, runs these copies, and the decoder's dense layers as NEON register blocks (6 frames x 16
output channels, fused multiply-adds, so not bit-exact); the head keeps the portable kernel there.

The AVX version of the decoder's `Conv` kernels blocks 6 frames x 16 output channels in 12 of the 16 ymm registers
(4 x 24 measured the same; 5 x 16, 4 x 16 and 3 x 32 were slower). It multiplies and adds separately in input-channel
order, as the portable loop does, so it stays bit-exact. The `avx2+fma` kernel set uses the same blocks with fused
multiply-adds: 49.9 dB minimum SNR under qemu's Haswell emulation, not yet timed on real AVX2 hardware (the 9950X
numbers below predate it).

"vs reference" compares against the audio of a portable build with the portable kernels (`build.sh --golden`): every
build and kernel has to stay above 40 dB SNR, and the ones listed as bit-exact give identical samples.

The AVX2+FMA kernel (picked on CPUs from Haswell, 2013, on) can't run on this Xeon. Its accuracy was checked on the
release binary under qemu's AVX2 emulation: 49.4 dB minimum SNR over the 15 lines. Fused multiply-add rounds
differently, so it isn't bit-exact.

### AVX2 and AVX-512 on a Ryzen 9 9950X

Machine: AMD Ryzen 9 9950X (Zen 5, 2024), Linux 7.3, Rust 1.100.1, otherwise idle. The same bench set, best of 5 passes,
one thread; the kernels forced with `GLADOS_KERNEL`. Measured 2026-12-13.

| Build | Kernel | Real time | Decoder | Head + iSTFT | First audio (median) | vs reference (min SNR) |
|---|---|---|---|---|---|---|
| `--cpu portable` (glibc) | avx | 1.18% | 0.85% | 0.08% | 70 ms | bit-exact |
| `--cpu portable` (glibc) | avx2+fma | 1.18% | 0.86% | 0.07% | 71 ms | 49.4 dB |
| `--cpu portable` (glibc) | **avx512** | **0.43%** | 0.16% | 0.05% | 26 ms | 49.9 dB |
| `--cpu native` | avx | 0.89% | 0.63% | 0.07% | 50 ms | bit-exact |
| `--cpu native` | avx2+fma | 0.86% | 0.60% | 0.06% | 48 ms | 49.4 dB |
| `--cpu native` | **avx512** | **0.38%** | 0.15% | 0.05% | 23 ms | 49.9 dB |

The AVX-512 version runs whole layers as a register-blocked matrix product over repacked weights (`Conv` in
`engine/webtts/src/kern.rs`) and needs only `avx512f`. The head and iSTFT (`engine/webtts/src/head.rs`) render 8 head
frames at once, 16 with AVX-512; one frame at a time they took 0.35% (portable build) and 0.29% (native). That stage is
bit-exact with every kernel.

## Apple silicon: the macOS system voice and CLI (`engine/apple`)

Measured 2026-11-07 on an **M5 MacBook** (macOS 26.6) and an **M1** (macOS 27.2). The decoder runs on the Neural
Engine (all 82 layers); F0Net on Core ML's CPU; the rest in Rust.

**Speed (M5, a 6.3 s sentence, warm)**

| Stage | Rust only (CPU) | Core ML |
|---|---|---|
| prep (G2P to decoder output) | 96 ms | 23-37 ms (decoder on the ANE) |
| render (head + iSTFT, Rust) | 32 ms | 32 ms |
| the decoder alone, 512 frames | | ANE 0.39 ms, Core ML CPU 4.57 ms |

**First audio**

| Path | GLaDOS | Samantha (macOS default) | Zoe (Premium) |
|---|---|---|---|
| M5, library, warm | 64-87 ms (Rust only: 144 ms) | | |
| M5, AVSpeechSynthesizer.write, fresh process | 174 ms | 246 ms | 374 ms |
| M1, AVSpeechSynthesizer.write, fresh process | 284 ms | 919 ms | |

About 130 ms of the fresh-process numbers is the speech system's own start-up (a one-word line takes 143 ms on the
M5).

**Energy (M5, a 40 s paragraph spoken in real time; the synthesizing process only)**

| Voice | Energy | Per second of speech |
|---|---|---|
| **GLaDOS** (system voice, paced) | 0.46-0.48 J | ~12 mJ |
| Samantha (compact, the default) | 0.58-0.60 J | ~19 mJ |
| Zoe (Premium) | 3.27-3.31 J | ~113 mJ |

GLaDOS paces its work: the first piece runs at interactive priority, the rest at background priority on the
efficiency cores, just ahead of playback. Synthesizing everything at once on the performance cores took 2.1 J for the
same paragraph (6.8 J without Core ML). The Neural Engine itself drew about 40 mJ.

**Accuracy:** the Neural Engine path against the Rust path, 40.8-41.0 dB SNR (the decoder runs in fp16); Core ML CPU
against Rust, 63.5 dB. F0Net stays in fp32: in fp16, TuneGRU's 12-TET snap picks different notes.

**First run:** Core ML compiles one decoder model per length bucket (12 of them, 118 MB cached). On the M5 that took
0.1-0.2 s each; on the M1 the whole set took about 50 minutes in the background, while lines whose model wasn't ready
ran on the Rust path.

## Sipeed Maix Dock (Kendryte K210, 2 RISC-V cores at 390 MHz, KPU)

Everything runs on the board: G2P, PhonemeNet, melody and pitch on the second core, preparing the next line during
playback; the decoder on the KPU; the head and iSTFT on both cores. Decoder + head: **40-46% of real time**, so the
board speaks a book in real time. Output against the host's int8 simulation: 44-47 dB SNR. Details in
`engine/README.md`.
