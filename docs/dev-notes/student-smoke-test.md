# Student smoke test (2026-10-15)

Spec: the "GLaDOS-TTS Student Distillation Spec" Claude doc (export of Oct 14, 2026).
Code: `tools/student/model.py`, `tools/student/smoke.py`. Outputs: `~/hdd/machine-learning/tts/student/smoke/`.

## Skeleton at the starting sizes

| | |
|---|---|
| PhonemeNet (embedding 192, 6 conv-k3 blocks, 1-layer BiLSTM, 3-block duration predictor) | 1.10M params |
| FrameNet (F0/energy predictor 4 x 128, decoder 12 x 256, head 771) | 2.84M params, 2.83M MAC/frame |
| Frame-rate ONNX ops | Conv, LeakyRelu, Add, Concat (all allowed) |
| BN folding / chunked synthesis | max error 9e-6 / 6e-6; receptive field 33 frames, 17 frames of context per side |
| x86 single thread (ONNX Runtime, 1 s chunks) | RTF 0.021 at 24 kHz hop 256; 0.028 at 16 kHz hop 128; PhonemeNet 0.001 |

Pi 5 (Cortex-A76) is expected at roughly 3-5x the x86 time, so RTF ~0.06-0.10: not yet measured on a board.

## Structural notes vs the spec

- The length regulator sits between the phoneme-rate and frame-rate parts, so there are two exported
  networks (`phoneme_net.onnx`, `frame_net.onnx`), not one.
- The head's (cos, sin) normalization needs sqrt and divide, which are not in the frame-rate op set; it
  runs in the iSTFT glue (`istft_glue`), outside the network.

## K210 (nncase 1.9.0, env `nncase-k210`, Python 3.10: the last nncase with K210 support)

- The 1-D convs export as Conv2d on [N, C, 1, T] with 3x3 kernels whose other rows are zero (the KPU only
  takes 1x1 and 3x3). nncase 1.9 accepts the graph (after onnxsim shape inference) and compiles it with
  uint8 PTQ.
- **kmodel = 14.8 MB**, against ~8 MB of on-chip SRAM. The zero-padded 3x3 kernels triple the conv
  weights, and that alone makes the naive 1xT layout unworkable.
- The graph splits into **40 KPU regions**: convs run on the KPU, but the residual adds (and concats)
  fall back to the CPU between regions, so every block round-trips through main memory.
- Not yet tested: the board itself (layer timing, peak memory), the FFT unit's maximum size.

## What this changes for the K210 build

Candidates, cheapest first:
1. Fold time into the 2-D image so a 3x3 kernel does real work: e.g. T split into rows of W frames with
   the kernel's vertical taps used as extra time context, or channels traded for time (space-to-depth).
2. Replace residual adds with structures the KPU fuses (plain conv chains with activations), keeping
   skip connections only every few blocks.
3. Shrink FrameNet for the K210 build (e.g. 128-192 ch decoder), since weights, not compute, are the limit.
The Pi build is unaffected: the 1-D ONNX runs everything the spec asks for.

## Fitting the K210: depthwise-separable + plain chain (2026-10-15)

| FrameNet variant | params | kmodel | x86 RTF (24 kHz) |
|---|---|---|---|
| dense k3 + residual adds (spec start) | 2.84M | 14.8 MB | 0.021 |
| depthwise-separable (`--block dws`) + residual adds | 1.15M | 8.1 MB | 0.010 |
| depthwise-separable, plain chain (`--no-residual`) | 1.15M | **1.26 MB** | 0.010 |

- Depthwise k3 + pointwise 1x1 cuts weights ~2.5x, and in the 3x3 KPU layout only the tiny depthwise
  kernel pays for the zero rows.
- The residual adds were most of the 8.1 MB. A plain chain at inference needs reparameterization at
  training time: MobileOne-style parallel branches (k3 + k1 + identity, each with BN) inside each conv,
  folded into one conv at export. A residual around a nonlinearity cannot be folded, so the training-time
  block keeps skips only inside the linear part.
- nncase still reports 36 KPU regions for both; whether those are per-layer regions or CPU fallbacks
  needs the board.
- Weight streaming from SPI flash (MaixPy's `kpu.load_flash` style, per-layer double buffering) is the
  fallback for bigger models: bandwidth needed = model size / chunk length (3 MB at 1 s chunks = 3 MB/s,
  well inside QSPI flash). An SD card over SPI (~2-6 MB/s, no SDIO on the K210) is storage, not a place
  to run from.
