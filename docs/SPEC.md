# GLaDOS-TTS Student Distillation Spec

As of Oct 15, 2026. Living copy: the Claude doc of the same name; this file is the repo copy. Smoke-test
results: `docs/student-smoke-test.md`. Code: `tools/student/`.

## Goal and targets

Distill the existing StyleTTS2 teacher into a single-speaker, StyleTTS-shaped student that is legal on a Kendryte K210 by construction and ships first on a Raspberry Pi 5.

- **Primary target:** Pi 5, sharing the CPU with other workloads. Budget: well under one core at real time, chunked streaming.
- **Stretch target:** K210 via nncase, int8, I2S audio out.
- **Design rule:** every frame-rate layer must be accelerator-legal on the K210; phoneme-rate layers only need to be CPU-cheap. The Pi runs the same architecture (fp32/fp16 or int8, at 24 kHz), so K210 compatibility costs the Pi little.

Sizes and depths below are starting points, not commitments. The hard constraints are what keeps the K210 port possible; everything else is expected to move once training shows where capacity matters.

## Constraints

Hard constraints stay fixed through every reshape; soft defaults are where training starts.

**Hard (K210-legal by construction)**

- **Frame-rate accelerator modules** (F0/energy predictor, decoder) are strictly accelerator-legal:
  - Ops: conv with kernel 1 or 3 along time, batch norm (folded into conv at export), ReLU or LeakyReLU, add, concat. Stride-2 downsample and nearest-neighbour upsample only if the smoke test shows the accelerator handles them.
  - Not allowed: LSTM, attention, LayerNorm, GELU, Snake, dilation, AdaIN with a runtime style.
  - On the K210 the deployed graph is a plain conv chain (no residual adds; see the smoke test): train with MobileOne-style reparameterizable branches and fold them at export. Depthwise-separable convs keep the 3x3 KPU layout small.
- **Phoneme-rate modules** (text encoder, duration predictor) may use a small LSTM or a few attention layers. At roughly 10–15 steps per second of speech they are cheap on the K210's CPU and the Pi alike, and they carry most of the prosody quality.
- Fixed single style: every style-conditioned scale and bias is a constant and is folded into weights at export.
- Bounded receptive field in frame-rate modules, so synthesis works in overlapping chunks.
- iSTFT happens outside the network. FFT size at most 512 (believed to be the K210 FFT unit's limit; verify against the datasheet).
- int8 quantization-aware training before K210 deployment; the Pi may stay fp32.
- On the K210, int8 weights plus peak activations fit SRAM (about 8MB total on-chip; nncase's memory report is the real number).

**Soft (starting points)**

| Setting | Start | Likely alternatives |
| --- | --- | --- |
| Sample rate | Pi: 24 kHz (teacher's native rate); K210: 16 kHz | Pi at 22.05 kHz if 24 kHz is too slow under load |
| FFT size / hop | 512 for both; hop 256 at 24 kHz (~94 frames/s), hop 128 at 16 kHz (125 frames/s) | larger hop to cut frame rate (Pi only; see int8 output strategy) |
| Decoder width × depth | 256 ch × 10–12 blocks (dense) or depthwise-separable at the same width | narrower and deeper if receptive field is short |
| Encoder / predictor width | 192 / 128 ch, optional 1-layer BiLSTM in the encoder | shift capacity toward the F0 predictor if prosody is flat |
| Precision on Pi | fp32 first, then int8 | fp16 if int8 audibly degrades |

## int8 output strategy

Goal: keep K210 int8 quantization from degrading audio. Principle: the accelerator only outputs smooth, perceptually scaled features; anything precision-critical runs in float on the CPU.

1. **Output domain.** The head predicts log-magnitude (not linear magnitude or waveform) plus cos/sin phase pairs.
2. **Float output head.** The final 1x1 projection to spectra runs on the CPU in float, not on the accelerator. The decoder network ends at its last int8 feature layer, and the export splits there cleanly (`DecoderNet` / `SpectralHead`). If the CPU cost is too high on the K210, reduce frequency bins rather than moving the head back to int8. Cost: 256 × 771 MAC per frame, about 25M MAC/s at 125 frames/s.
3. **F0 smoothing.** Predicted log-F0 gets a light low-pass/interpolation on the CPU before it is used (int8 log-F0 steps are ~16 cents over 50–500 Hz, near audible in glides). So the F0/energy predictor is its own accelerator network (`F0Net`), its output leaves the accelerator, is smoothed in float (`smooth_f0`), and enters the decoder as input.
4. **Overlap-add.** Keep FFT 512 / hop 128 on the K210 so 4-frame overlap averages quantization noise. Don't increase the hop on the K210 without checking int8 quality.
5. **QAT with the CPU stages in the graph.** During quantization-aware training, fake-quantize the accelerator parts only (F0Net, DecoderNet), run the float head, F0 smoothing and iSTFT in the training graph, and compute all losses (spectral, GAN, feature matching) on the final waveform, so the model learns to compensate for the K210's actual errors.
6. **Fallback (not built yet).** If int8 still sounds rough after QAT, switch to a source-filter split: the CPU generates a float excitation (F0-driven harmonic oscillator bank + noise) and the network predicts only harmonic amplitudes and noise-band levels. A middle option is feeding an F0-driven harmonic source into the existing decoder (also under "Where reshaping is likely"). The module boundaries above make this swap local: the smoothed float F0 is already on the CPU, and the predictors don't change.
7. **Evaluation.** Report every metric for three variants: fp32; int8 accelerator + float CPU stages; fully int8. That shows how much each CPU stage recovers.

## Style presets (delivery control)

The teacher's style vector (128 acoustic + 128 prosodic) carries the delivery. The student takes it as an input,
so delivery can be chosen at runtime, and the teacher's per-utterance randomness becomes learnable (stage 1
showed a deterministic student without it sits at the teacher's own render-to-render floor).

- **Clusters.** k-means (k=6) on the prosodic half of the 962 real lines' style vectors
  (`~/hdd/machine-learning/tts/style_clusters/`): 0 chatty sarcasm, 1 flat deadpan, 2 announcer (the Portal 1
  cluster), 3 quick blurt (mostly co-op credits), 4 needling taunt, 5 rant / menace (boss fight). Weak
  separation (silhouette ~0.10): presets are regions of a continuum, and blends are valid.
- **Injection.** Additive: a CPU projection of the style vector is added to PhonemeNet features and fed to
  F0Net/DecoderNet as extra constant input channels of their first 1x1 conv, so on the K210 a preset is a
  runtime input (no recompile). If additive conditioning is not enough, FiLM scales/shifts per block, folded
  into the conv weights for a chosen preset at export (one kmodel per baked preset).
- **Choosing a preset.** The text's author tags it: an agent or chat LLM attaches a preset to each message;
  navigation maps events to presets (route start and instructions: announcer/deadpan; missed turn, U-turn,
  reroute: taunt, rant on repeats; arrival: sarcastic praise). Untagged text: a small local LLM as a
  single-token classifier (options A-E, logits restricted to A-E, fallback deadpan), with cheap rules first
  ("The Enrichment Center" -> announcer; a leading "Blue,"/"Orange," -> taunt). Text alone predicts the
  cluster about 45% of the time (bag of words; chance 17-20%), so tags beat inference.
- **Data.** A style slice of the corpus re-renders ~9k lines with cluster centres as the reference style
  (nav asides by situation, the rest uniform), stored with `style_cluster`; every clip stores the style
  vectors it was rendered with.

## Pipeline and modules

The student keeps StyleTTS's explicit duration and F0/energy interfaces but replaces every frame-rate recurrent and attention block with convs.

```
PHONEME RATE (CPU on both targets)
  phonemes -> PhonemeNet: text encoder -> duration predictor -> [length regulator, CPU]
                               |                                  ^
                               +--------- encoder features -------+
FRAME RATE (~94 frames/s on Pi, 125 on K210)
  [length regulator] --aligned features--> F0Net (accelerator) --> [smooth_f0, CPU float]
  [length regulator] --aligned features--> DecoderNet (accelerator) <--smoothed F0, energy--
  DecoderNet features --> [SpectralHead, CPU float: log-mag + cos/sin] --> [iSTFT + overlap-add] --> audio
```

Bracketed steps run outside the accelerator. The exported networks are PhonemeNet, F0Net and DecoderNet; SpectralHead is a float weight matrix applied by the host.

| Module | Rate | Starting shape | Trained against |
| --- | --- | --- | --- |
| Phoneme embedding | phoneme | teacher's phoneme set, 192-d | end-to-end losses |
| Text encoder | phoneme | 6 residual conv-k3 blocks, 192 ch, optional 1-layer BiLSTM | end-to-end losses |
| Duration predictor | phoneme | 3 conv-k3 blocks or a small BiLSTM, 128 ch, outputs log-duration | teacher durations |
| Length regulator | phoneme to frame | integer repeat on CPU (teacher durations are converted to the target frame rate by cumulative rounding) | nothing (deterministic) |
| F0Net (F0 / energy predictor) | frame | 4 conv-k3 blocks, 128 ch, outputs log-F0, voicing, energy | teacher F0, voicing, energy |
| F0 smoothing | frame | short low-pass on log-F0 in float, CPU | nothing |
| DecoderNet | frame | 1×1 input projection, 10–12 conv-k3 (or depthwise-separable) blocks, 256 ch, optional one down/up pair; ends at the last feature layer | GAN, spectral and feature-matching losses |
| SpectralHead | frame | float 1×1 projection to 257 log-magnitude + 257 cos/sin pairs, CPU | through decoder losses |
| iSTFT | frame to sample | FFT 512, hop 256 (Pi, 24 kHz) or 128 (K210, 16 kHz), overlap-add, outside the network | nothing |

## Synthetic data

The student is only as accurate as the filtered teacher output, so data generation and filtering get as much attention as the architecture.

- **Text:** phonetically diverse English well beyond the original game lines, plus GLaDOS-style lines. Normalize numbers, abbreviations and symbols before phonemizing.
- **Phonemes:** StyleTTS2 phonemizes with espeak-ng; use exactly that phonemizer, language setting and phoneme set. Every student front end (espeak-ng on the Pi, the lexicon on the K210) must reproduce it.
- **Teacher sampling:** the corpus run freezes the timbre half of the style (alpha 0, reference style from the real lines) and keeps the prosody half text-driven (beta 0.7). Diffusion noise is random per utterance, so the stored style vectors are what make the targets learnable (see Style presets); `render --fixed-noise SEED` gives a fully deterministic teacher instead.
- **Store per utterance:** phoneme IDs, teacher durations, frame-level F0 and energy (resampled to the student frame rate at load time), waveform at the teacher's 24 kHz (resampled per target at load time), and the style vectors used. Teacher decoder features are optional and large; store them for a subset only if feature distillation is used.
- **Size:** start with tens of hours and grow if the student underfits prosody. Generation speed, not student training, is the bottleneck.
- **Filtering:** run Whisper on every sample and drop high character-error-rate outputs. Also drop duration outliers and F0 tracks with implausible voicing.
- **Held-out set:** a fixed evaluation text set that is never generated into training data.

Current corpus (2026-10-15): 34,975 utterances, 51.3 h; 31,130 kept by the filter (47.5 h), `corpus_work/render/keep.txt`.

### StyleTTS2 intermediates exported

| Intermediate | Stored as | Used for |
| --- | --- | --- |
| Token ids | `tokens` | inputs |
| Predicted durations | `dur`, frames of 600 samples (25 ms) per token | duration predictor target |
| F0 and energy | `f0`, `energy`, one value per 300 samples (12.5 ms) | F0/energy predictor targets, resampled to the student frame rate |
| Style vectors | `style_ref`, `style_s` (128 each) | fixed style; per utterance |
| Alignment | derived from `dur` | length regulation for decoder training |

## Training stages

Train in four stages so each part can be debugged alone before end-to-end fine-tuning.

1. **Predictors.** Train the text encoder, duration predictor and F0/energy predictor against teacher targets: L1 on log-duration, L1 on log-F0 over voiced frames, BCE on voicing, L1 on energy. Fast and stable.
2. **Decoder on teacher features.** Feed the decoder teacher durations, F0 and energy (teacher forcing). Losses: multi-resolution STFT or mel L1, GAN with multi-period and multi-resolution discriminators (Vocos-style), discriminator feature matching. Optionally add feature distillation from teacher decoder layers through small projections. Discriminators are training-only, so their size is unconstrained.
3. **Joint fine-tune.** Switch the decoder to the student's own predicted durations and F0 to close the train/inference gap.
4. **Quantization-aware training.** int8 with per-channel weights on the accelerator networks only, with the float head, F0 smoothing and iSTFT in the training graph (see int8 output strategy). Watch the output head range: the log-magnitude range needs clipping.

Track fp32, int8 accelerator + float CPU stages, and fully int8 results separately at every stage after 2, so quantization loss is never confused with model loss.

## Smoke test

See `docs/student-smoke-test.md` for results. Checklist:

- [x] Build the skeleton with the hard-constraint op set only.
- [x] Export to ONNX and compile with nncase for the K210 (nncase 1.9.0, the last release with K210 support).
- [ ] On the board, record which layers run on the accelerator vs. fall back to the CPU, peak memory, and latency per chunk.
- [ ] Find out how a 1D time sequence maps onto the accelerator's 2D image layout. Tried: [N, C, 1, T] with 3x3 kernels whose other rows are zero; it compiles, and with depthwise-separable plain chains it fits (1.26 MB).
- [ ] Confirm the FFT unit's maximum size and run one iSTFT frame through it.
- [ ] Run the same ONNX on the Pi 5 and record real-time factor single-threaded, with the usual background load running.

Anything that fails here changes the hard constraints, not the training plan.

## Export and deployment

- **Export steps:** fold the fixed style constants, reparameterized branches and batch norm into conv weights, then export PhonemeNet, F0Net and DecoderNet to ONNX and the SpectralHead as float weights.
- **Pi 5:** ONNX Runtime or a similar CPU engine; phonemize with the same phonemizer used for training. Length regulation, F0 smoothing, the head, iSTFT and overlap-add in host code. Synthesize in overlapping chunks so playback starts before the sentence ends.
- **K210:** compile F0Net and DecoderNet with nncase. PhonemeNet, length regulation, F0 smoothing, the float head and overlap-add run on the CPU, iSTFT on the hardware FFT unit, audio out over I2S. Front end: a compressed lexicon in flash, generated by running espeak-ng over a word list so conventions match, plus a tiny neural G2P model for out-of-vocabulary words. Until that exists, phonemes come from a host over serial.

## Evaluation

Every metric is measured on the held-out text set, relative to the teacher, for fp32, int8 accelerator + float CPU stages, and fully int8.

| Metric | Measures | How |
| --- | --- | --- |
| ASR character error rate | Intelligibility | Whisper on student vs. teacher output |
| Speaker similarity | Timbre fidelity | Cosine similarity of speaker embeddings (e.g. ECAPA) |
| Duration error | Timing | Mean absolute log-duration error vs. teacher |
| F0 RMSE | Intonation | Voiced frames, vs. teacher F0 |
| Real-time factor | Pi 5 speed | Single thread, under normal background load |
| Latency per chunk | K210 speed | Measured on the board |
| Listening set | Overall quality | Fixed sentences, A/B against the teacher |

## Where reshaping is likely

| Symptom in training | Likely reshape |
| --- | --- |
| Timbre good, prosody flat or monotone | Add or grow the phoneme-rate BiLSTM or attention first (cheap on both targets); then move capacity to the F0 predictor; last resort, distill a tiny PL-BERT |
| Buzzy or phasey artifacts | Phase head is the bottleneck: add receptive field (a down/up stage, or more depth if the K210 rejects striding) |
| Phase prediction stays poor despite capacity | Add an F0-driven harmonic-plus-noise source (NSF/DDSP-style) so the decoder only shapes it; usually cheaper than a bigger decoder |
| int8 audibly worse than fp32 | Follow the int8 output strategy; check which layers saturate |
| Pi build at 24 kHz too slow under load | Raise the hop or drop to 22.05 kHz before shrinking channels |
| Decoder dominates compute with headroom left | Raise hop size to cut frame rate before cutting channels (Pi; on the K210 keep hop 128) |
| F0 predictor and decoder learn redundant features | Merge the frame-rate predictor into the decoder's first blocks (would move F0 smoothing; revisit the int8 strategy) |

Any reshape must stay inside the hard constraints; rerun the smoke test after a structural change.

## Open questions

- [x] Which StyleTTS2 intermediates does the current corpus run save? Tokens, durations, F0, energy, style vectors.
- [ ] Lexicon size in flash: how many words fit after compression, and how much flash is left for weights?
- [ ] Distill teacher decoder features, or rely on output-level losses only?
- [ ] Does the accelerator support stride-2 conv and nearest upsample for 1D layouts? (answered by the smoke test on the board)
- [ ] Claude as a phoneme-speaking front end: have Claude phonemize a few hundred sentences, diff against espeak-ng, and measure phoneme error rate. If low, the K210 can skip G2P for Claude output.
