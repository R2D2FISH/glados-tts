# GLaDOS student TTS: architecture and training

As of 2026-10-23. A description of the system as it now stands, end to end, and of how each part is trained.
`docs/SPEC.md` holds the original targets and hard constraints; `docs/HANDOFF-student.md` is the dated lab notebook
(every number here comes from it). Code: `tools/student/`.

## 1. What the student is

A small text-to-speech model that sounds like our StyleTTS2 GLaDOS fine-tune (the *teacher*), runs on a
Raspberry Pi 5 with headroom, and stays legal on a Kendryte K210 (Sipeed Maix Dock) by construction. It keeps
StyleTTS's explicit interfaces: phoneme durations, a pitch/voicing/energy contour, and a decoder that turns
those into sound. Everything recurrent or attention-based lives at phoneme or word rate, on the CPU; everything
at frame rate is a plain stack of k3/k1 convolutions that the K210's KPU can run in int8.

Two variants share one architecture:

| | Pi 5 | K210 |
| --- | --- | --- |
| Sample rate / hop | 24 kHz / 256 (~94 frames/s) | 16 kHz / 128 (125 frames/s) |
| FFT | 512 | 512 (the FFT unit's size) |
| Frame-rate nets | fp32 (int8 later if needed) | int8 on the KPU, our own compiler |
| Everything else | CPU, float | CPU (RISC-V, 400 MHz), float; iSTFT on the FFT unit |

Delivery is chosen per message from five **presets** (sarcasm, announcer, deadpan, taunt, rant): k-means centres
of the teacher's prosodic style space, measured on the real game lines. Announcer is the Portal 1 cluster. The
agent or navigation layer tags each message with a preset.

## 2. Runtime pipeline

```
text --espeak-ng--> phoneme ids                                   (Pi: espeak-ng; K210: lexicon + tiny G2P)
preset --> StyleProj (CPU, once per utterance) --> phoneme offset, 16 style channels, FiLM coefficients
                                                   (FiLM is folded into the weights per preset at export)
PHONEME / WORD RATE, CPU
  phonemes + offset --> PhonemeNet --> encoder features [192 x L], log-durations
  durations --> length regulator (integer repeat) + frame position channels
  per-word features --> melody model --> one pitch level per word (50-cent bins around the preset's median)
FRAME RATE
  aligned features + style + position + word-level channels --> F0Net (KPU) --> log-F0, voicing, energy
  --> F0 prep (CPU float: hard voicing, pitch interpolated over gaps, smoothing)
  aligned features + prepared F0/voicing/energy --> DecoderNet (KPU) --> 384 feature channels
  --> SpectralHead (CPU float) --> per bin: log-magnitude, phase correction, aperiodicity gate
  --> harmonic-plus-noise synthesis + iSTFT (CPU; FFT unit on the K210) --> audio
```

The split points are deliberate. The accelerator only produces smooth, perceptually scaled features (log-F0,
log-magnitude, conv features); anything precision-critical (pitch smoothing, the spectral projection, phase,
overlap-add) runs in float on the CPU. That is the *int8 output strategy* of SPEC.md, and it is why F0Net and
DecoderNet are separate networks with a CPU stage between them.

## 3. Modules

### 3.1 Front end and presets
- **Phonemes:** espeak-ng IPA, exactly as the teacher was trained (`tools/corpus/frontend.py`), 178-symbol table.
  Hawaiian place names have their own rules (ʻokina as a word break, stress tables, duration shaping). The K210
  will use a compressed lexicon plus a small G2P model (deep-phonemizer, ~99% held-out word accuracy).
- **Presets:** each is a fixed 256-d teacher style vector (128 acoustic + 128 prosodic). The acoustic half is the
  same for every preset (timbre frozen to the reference voice); the presets differ in the prosodic half.

### 3.2 StyleProj (CPU, once per utterance)
A small MLP from the 256-d style to (a) an additive offset on PhonemeNet's embeddings, (b) 16 constant
frame-rate channels fed to F0Net's input, and (c) FiLM scales and shifts for PhonemeNet's duration branch and
every F0Net block. All FiLM heads are zero-initialized, so FiLM fine-tunes start at the identity. On the device,
FiLM folds into the conv weights per preset (exact to 1e-5): one compiled F0Net per preset, zero runtime cost.
843k parameters, almost all of them FiLM heads; none ship (only their per-preset outputs do).

### 3.3 PhonemeNet (CPU, phoneme rate)
Embedding (192) -> 6 residual conv-k3 blocks -> 1-layer BiLSTM (residual) -> encoder features. A duration branch
(3 conv-k3 blocks at 128 channels, preset FiLM) predicts log-durations. 1.1M parameters. At ~10-15 phonemes per
second of speech it is cheap on both targets. The BiLSTM is the only whole-sentence context the frame-rate nets
get, so it carries much of the prosody.

### 3.4 Length regulator and position channels (CPU)
Predicted durations are rounded cumulatively to integer frames, and encoder features are repeated per frame.
Four **position channels** tell F0Net where each frame sits: its position in the phoneme, the phoneme's log
length, and its position in the word and in the phrase (spaces and punctuation close a word, punctuation closes
a phrase). These replaced per-utterance noise inputs, which only produced "wiggly" pitch.

### 3.5 Melody model (CPU, word rate)
GLaDOS's pitch moves in discrete notes joined by glides, so the melody is planned at word level and the contour
inside words is left to F0Net.

- **Input per segment** (word or separator): PhonemeNet features averaged over its phonemes, the preset's style
  channels, log segment length and a word flag (210-d).
- **Network:** "hybrid": 2 blocks, one RWKV-4 block (token shift, decaying WKV recurrence, squared-ReLU channel mix)
  and one bidirectional attention block, d 128, hidden 256. 321k parameters. Non-autoregressive: the whole sentence
  at once, no drift.
- **Output:** a class per word, the word's median pitch in 50-cent bins relative to the preset's median (49 bins;
  medians 152-168 Hz). Decoding is the argmax.
- **Why classes, not regression:** the teacher's alternatives average out under L1 or L2 to a flat, hedged melody;
  a classifier commits to one pattern.

The chosen level reaches F0Net as three channels on every frame: the level in units of 600 cents, a word flag, and
a separator flag (x10 gain, so a low-LR fine-tune can pick them up).

### 3.6 F0Net (KPU, frame rate)
1x1 input projection (192 features + 16 style + 4 position + 3 word-level channels = 215) -> 4 RepDW blocks at
128 channels with preset FiLM -> 1x1 to (log-F0, voicing logit, energy). 100k parameters, 117 KB compiled.
Receptive field 9 frames. Bit-exact on the board, 1.7-3.8 ms per utterance.

### 3.7 F0 prep (CPU float)
`decoder_f0e`: voicing becomes a hard +-4 logit, log-F0 is interpolated across unvoiced frames (F0Net's values
there mean nothing), then `smooth_f0` (7-tap Hann on log-F0, 5-frame moving average on voicing). The decoder was
trained on teacher contours prepared the same way; feeding it F0Net's soft voicing made voiced speech breathy. A
+45-cent offset is a stopgap for the decoder rendering slightly flat, until the runtime-input fine-tune (5.6).

### 3.8 DecoderNet (KPU, frame rate)
1x1 input projection -> 16 RepDW blocks at 384 channels. Each RepDW block trains as
`act(BN(dw3 x) + BN(dw1 x) + BN(x))` then `act(BN(pw x) + BN(x))` and folds at export into one depthwise k3 plus
one pointwise 1x1, with no adds (the KPU runs plain chains). 2.47M parameters deployed (~2.5 MB int8), receptive
field 33 frames (~350 ms at 24 kHz), an estimated ~120 ms of KPU time per 730 frames. It ends at its last int8 feature layer.
Optional preset FiLM exists (`--dec-film`) but did not fix what it targeted (6.2) and is off.

### 3.9 Spectral head and harmonic-plus-noise synthesis (CPU float) -- new, under test
The head is a float 1x1 projection from the decoder's 384 channels. Per frequency bin (257) it outputs a
log-magnitude **M**, a phase correction **r** (a cos/sin pair, normalized), and an aperiodicity gate **a**.

A **harmonic source** is built from the prepared F0: a band-limited sum of every harmonic of F0 below 0.95 x
Nyquist at unit amplitude, times voicing, in closed form (3 sines per sample). Its STFT **S** on the decoder's own
frames supplies the phase. Per bin:

```
c = |S| / (|S| + 1)            source presence: ~0 in unvoiced frames and far from any harmonic
h = (1 - a) * c                harmonic share
Y = M * ( sqrt(h) * r * S/|S|  +  sqrt(1 - h) * u )      u = random unit phasors
```

then iSTFT with overlap-add. Voiced harmonics keep the source's frame-to-frame phase coherence; unvoiced frames
come out as noise at the predicted magnitude; the gate sets how noisy each band is.

**Why:** both of StyleTTS2's decoders get an F0-driven source like this (SineGen). The previous head predicted raw
phase per frame at hop 256, and its frame-to-frame phase errors became noise between harmonics: about 0.8 dB of
extra aperiodicity at 2.5-5 kHz on every preset. That was the "grit, less body" the user heard, most of all on
announcer, the teacher's purest preset. Checks so far: teacher magnitudes with source phase come out purer than the
teacher (2.5-5 kHz aperiodicity -9.8 to -11.8 dB vs -7.4), so the source sits on the right harmonics. The current
decoder with the new head, before any training, is already as pure as the teacher (-7.9 dB). The fine-tune
(`run_hn.sh`) is queued.

Device cost: 3 sines per sample, one extra FFT per frame and random phasors. The head grows from 297k to 396k float
weights.

### 3.10 Sizes and placement

| Module | Parameters | Pi 5 | K210 |
| --- | --- | --- | --- |
| PhonemeNet | 1.10M | CPU | CPU (needs int8/fp16 weights to fit SRAM) |
| Melody model | 0.32M | CPU | CPU |
| F0Net | 0.10M | CPU | KPU, one compiled net per preset |
| DecoderNet | 2.47M | CPU | KPU (per-preset only if decoder FiLM returns) |
| SpectralHead (hn) | 0.40M | CPU | CPU, float |
| Source, F0 prep, iSTFT | -- | CPU | CPU + FFT unit |

## 4. Deployment

- **Export:** fold BatchNorm and the RepDW branches into plain convs, fold each preset's FiLM and style channels,
  then compile.
- **K210:** our own KPU compiler (`tools/k210/kpu.py`): per-channel symmetric int8 weights, cross-layer
  equalization, per-layer empirical bias correction (without them int8 F0 was 100-650 cents off; with them 14-21
  cents RMSE vs float). Time is folded into rows with halos so long utterances fit the KPU's 2-D layout. The
  firmware is bare-metal Rust (`glados-k210`), with all bulk I/O by DMA; models load from the SD card.
- **Pi:** the same graph in a CPU engine, synthesized in overlapping chunks (every frame-rate net has a bounded
  receptive field).

## 5. Training and distillation

### 5.1 The teacher and the data
- **Teacher:** StyleTTS2 GLaDOS fine-tune, epoch 80, espeak-ng front end, timbre frozen to the reference
  (alpha 0), prosody text-driven (beta 0.7).
- **Preset corpus (audio):** 31,952 lines rendered with each preset's style centre and fixed noise seed, filtered by
  Whisper CER, speaking rate, pitch level and spread, speaker similarity and pauses: 28,352 kept, 42.2 h. 476 lines
  held out for evaluation (432 after filtering). Each render stores tokens, durations, F0, energy and the style
  vectors used, next to the 24 kHz audio.
- **Prosody-only distillation (no audio):** 150,239 lines of public-domain books (Gutenberg) through the teacher's
  front half only: durations, F0, energy and style. Cheap enough to render in bulk, and the melody model's main
  data source.

Everything is distilled, not learned from the real game audio: the student learns the teacher's function, so the
amount of data is limited only by render time.

### 5.2 Stage 1: duration and contour predictors
PhonemeNet, StyleProj and F0Net, trained against the teacher's targets with the preset as input: L1 on
log-duration, L1 on log-F0 over voiced frames, BCE on voicing, L1 on energy, plus a multi-lag log-F0 difference
loss (lags 1/3/9) for shape. Dropout 0.2, weight decay 1e-2, preset FiLM, position channels. Held out: log-duration
error 0.113 (best run), F0 about 205 cents, voicing 97.5%. On its own, F0Net's melody is flat (pitch spread ~0.72 of the
teacher's), which motivates the melody model.

### 5.3 Melody: word levels and the level-conditioned F0Net
1. **Codes:** each word's teacher pitch is quantized to its 50-cent bin around the preset's median
   (`prosody_codes --mode level`); 3.1M voiced words over the corpus plus distillation lines.
2. **Level-conditioned F0Net** (`train_swapd --codes`): F0Net fine-tuned with the teacher's word levels as input
   channels, so it learns to draw a contour through given notes.
3. **Melody model:** trained with cross-entropy on the codes. At runtime its predictions replace the teacher's.

Data is the lever here, not size (measured against the teacher; pattern correlation / move direction / error
after removing each line's offset):

| Melody model | corr | direction | error |
| --- | --- | --- | --- |
| F0Net alone (stretched) | 0.86 | 0.75 | 89 c |
| hybrid, corpus only | 0.85 | 0.74 | 87 c |
| + 60k distillation lines | 0.87 | 0.76 | 81 c |
| **+ 150k distillation lines** | **0.89** | **0.77** | **76 c** |
| same, 7x larger model | 0.88 | 0.77 | 78 c |
| teacher vs itself (0.9x vs 1.0x speed renders) | 0.92 | 0.82 | 65 c |

The large model peaks early and then memorizes, as Chinchilla-style scaling predicts at ~1.3 words per parameter
per epoch; the small one sees ~10.

**Two notes per word: grace notes (2026-10-23).** The user heard GLaDOS's "grace note" landings ("Good *news*")
missing from every student. Measured (`ornaments.py`): the teacher starts 39% of phrase-final words >= 400 c above
the note they settle on, then drops onto it (her clean grace notes drop in ~32 ms). A one-level code can't say there
are two notes, and F0Net, regressing over snaps at varying times, drew ramps: 12% even given the teacher's true
levels. The code became (settle level, upper-note bin, fast/slow drop) (`prosody_codes --mode settle_peak --snap`),
with a second melody head for the upper note:

| Phrase-final words | >= 400 c upper note | same words as the teacher | drop on her grace notes |
| --- | --- | --- | --- |
| teacher | 39% | | 32 ms |
| level codes, melody model (old student) | 11% | 23% | 32 ms, drawn as glides |
| upper-note codes, oracle F0Net | 36% | | 54 ms |
| upper-note codes, melody model | 29% | 57% (false alarms 4%) | 32 ms |
| + fast/slow drop, melody model | 33% | | 21 ms |

By ear (the user): "the upper notes and snaps are very noticeable and are much more convincing". Snaps are
under-picked (0.6% of words vs the teacher's 1.2%): a rare class under cross-entropy.

### 5.4 Stage 2: decoder on teacher features
DecoderNet and the head are trained with **teacher forcing**: the frozen stage-1 PhonemeNet's features at the
teacher's durations, plus the teacher's F0 and voicing prepared exactly as at runtime (3.7).

- **Losses:** log-mel L1 at three resolutions (FFT 512/1024/2048) x15, least-squares GAN with multi-period
  (2/3/5/7/11) and multi-resolution discriminators (41M parameters, training only), feature matching x2.
- **Schedule:** 1 s crops, batch 16, lr 2e-4 halving every 100k steps.
- **Growth:** 256x12 to 100k steps, then widened and deepened to 384x16 (Net2Net-style, function-preserving) and
  trained to 200k.
- **Student energy fine-tune:** 80% of clips get F0Net's predicted energy instead of the teacher's measured energy
  (30k steps, lr 5e-5; best at 20k). The measured contour carries recording detail no predictor has, and the decoder
  had learned to read voice quality off it, so with predicted energy it sounded dry. Pitch and voicing stay the
  teacher's, so the decoder never learns to ignore its pitch input.
- **K210 variant:** the same decoder, fine-tuned at 16 kHz / hop 128 from the 24 kHz weights (100k steps).
- **Harmonic-plus-noise head:** fine-tuned from the 24 kHz student-energy decoder (30k steps, lr 1e-4). The first
  run lost its purity by 10k steps. The noise gate had closed completely, but the per-bin phase correction learned to
  rotate harmonics frame to frame (0.6 rad/frame at 2-5 kHz): invented phase again. Cause: the conditioning F0 is
  smoothed and half a frame late against the harmonics in the teacher's wav. Refining it on the wav itself
  (`refine_f0.py`, pyworld stonemask) halves the rotation needed below 2 kHz. With it, the decoder on teacher
  contours is about twice as close to the teacher's purity (+0.33 dB excess aperiodicity vs +0.71). The full
  student isn't better yet (+0.71 vs +0.54): F0Net's smoothed contour isn't what the decoder trained on, which is
  step 2 of 5.6.

### 5.5 What didn't work, and what it taught
- **Whole-contour GAN on F0Net:** pitch spread reached the teacher's, but the user heard noise-driven wavers ("being
  chased by the adversary"). The preset teacher is deterministic, so the noise had nothing to model.
- **Per-frame swap discriminator for energy:** it only ever learned pitch. Energy error is a decoder-input
  mismatch, not a GAN problem (fixed by 5.4's student-energy fine-tune).
- **Autoregressive melody models** drift when free-running (corr 0.76); scheduled sampling didn't fix it.
  Nearest-neighbour melody retrieval put moves on the wrong words (corr 0.50).
- **Per-line delivery:** the teacher's per-line style variation is real (given the clip's own style, the melody
  model reaches corr 0.90), but it is only weakly predictable from text (ridge from averaged PhonemeNet features: R2 ~0.36 on the 128-d within-preset deviation), and prose distillation lines
  don't help predict it. Not used at runtime yet.
- **Decoder preset FiLM for grit:** the excess noise is the same on every preset, so per-preset scaling can't
  remove it; this pointed to the phase mechanism (3.9).
- **bf16 on the GeForce 3090:** slower for this depthwise-heavy model, and it made a GAN run go NaN.

### 5.6 Remaining steps
1. **Validate the harmonic-plus-noise head:** voice_quality at 5k/10k (target: announcer 2.5-5 kHz aperiodicity from
   -5.7 toward the teacher's -6.7, mel loss recovering), then listening. If it holds, port it to the K210 variant.
2. **Decoder fine-tune on its runtime inputs:** the full student front end at teacher durations (its own melody, F0
   and energy), with targets re-rendered by the *teacher's* decoder from exactly those contours (StyleTTS2's
   decoder takes F0 and energy as inputs). That closes the train/inference gap without teaching the decoder to
   ignore its pitch input, and should retire the +45-cent stopgap.
3. **Optional light joint pass:** unfreeze F0Net at a low learning rate under the audio loss, with the word-pattern
   metrics as a guardrail.
4. **Quantization-aware training** of the deployed graph (folded RepDW, folded FiLM, int8 fake-quant on the KPU
   nets only, float head, F0 prep and iSTFT in the graph, all losses on the waveform).
5. **More melody data:** the model is still data-limited; another ~150k distillation lines is the obvious next
   lever.

### 5.7 The latent-anchored campaign (planned, 2026-10-24)
Listening to the grace-note students, the user observed how deliberate every component of the teacher is, and that
"the entire structure needs contextual cues in some abstract latent format from the teacher". Each student module
learned the teacher's *outputs* at an interface (durations, contours, word codes), never the reasons for them. Those
live upstream, in PL-BERT's reading of the sentence and the per-line delivery style. The teacher's F0 predictor
doesn't read phonemes; it reads `d`, a per-token contextual latent that already includes the line's style:

```
teacher:  phonemes -> PL-BERT -> bert_encoder (d_en) -> prosody text encoder (+ style s) -> d -> durations, F0/energy
student:  phonemes + preset -> TCN (dilated convs) -> latent ~ d[:512]            (hint)
                               + global branch      -> utterance vector ~ s       (hint), FiLM into every TCN layer
          latent -> durations, melody model (picks the codes), F0Net (draws the contour)
```

- **Why a TCN:** convolutions are what the KPU runs. Kernel 3 with doubling dilations reaches 2^(L+1) - 1 tokens:
  8 layers (511) covers a p99 line (238-269 tokens). Its effective reach is much shorter than that (phrase
  level), so a global branch (mean-pool, MLP, FiLM) carries the sentence plan at constant cost. The KPU has no
  native dilation (to verify); a dilation-d layer can probably be a re-layout to d interleaved columns plus a plain
  3x1 conv.
- **Codes stay.** The latent is the context; the codes are the commitments. F0Net regressing a contour straight
  from a perfect latent would average again.
- **The interface:** the teacher's top ~128 PCA components per token (decorrelated, and small for the device).
- **Training (the user's design):**
  1. *Hint pretraining:* the TCN alone, regressing the teacher's latent.
  2. *The regulated pull:* the downstream modules (melody model, F0Net, durations) start from weights trained on
     teacher latents and read `z = z_teacher + a (z_tcn - z_teacher)`, with `a` drawn per component and per
     token from a Beta distribution whose mean ramps 0 -> 1 (`a` in {0, 1} is a hard channel swap, cf.
     BERT-of-Theseus' progressive module replacing). The downstream learns to tolerate the TCN's actual error
     direction; the hint loss pulls the TCN back toward the teacher. Neither may drift from the teacher baseline:
     - two speeds (TCN fast, downstream 5-10x slower);
     - an anchor batch of pure teacher latents every step, so the downstream can't learn to ignore them;
     - constraint targets instead of fixed weights: the anchor loss within eps of its baseline, the hint error
       falling, each with a multiplier raised by dual ascent while violated. `a` only ramps while both hold.
  3. *Pure-TCN finish* (`a` = 1), exactly as on the device.
- **Gate result (2026-10-24):** the melody model (level codes) reading the teacher's per-word latents instead of
  PhonemeNet's:

  | Melody input | val CE | corr | direction | error |
  | --- | --- | --- | --- | --- |
  | PhonemeNet (today) | 2.228 | 0.89 | 0.77 | 76 c |
  | PL-BERT `d_en` (text only) | ~2.17 | 0.91 | 0.79 | 70 c |
  | PL-BERT + the line's style s | 1.480 | | | |
  | prosody encoder `d` (text + style) | 0.909 | 0.98 | 0.91 | 26 c |
  | teacher vs itself | | 0.92 | 0.82 | 65 c |

  Text context alone is worth ~0.05 nats; **the per-sentence style s is worth ~0.6**. `d` is partly circular (the
  teacher's pitch is computed from it). s is a deterministic function of (text, preset): every render uses its
  preset's fixed noise seed. So the main job is a sentence encoder that predicts s from text; the ridge (linear, on the line's averaged PhonemeNet features) gets R2 ~0.36.
- **Sentence encoder, not a phoneme-level TCN:** sentence structure is word-scale (20-40 words), where attention is
  cheap and exact (well under 1M MACs, the K210's CPU is enough). The melody model's hybrid already is a word-level
  encoder; it becomes the shared one (an s head, per-word context broadcast to durations and F0Net). Its attention
  has no positional encoding, so word order comes only from the forward RWKV, and a word knows its distance from the
  start but not from the end, where the phrase-final figures live. A/B on s prediction (held-out R2) and melody CE,
  same data and snap codes, a 32-PC delivery head:
  1. hybrid (326k parameters);
  2. hybrid + a backward RWKV pass (392k; if it wins narrowly, also a widened hybrid at equal size);
  3. attention + relative position bias, no recurrence (310k): the conventional tiny transformer, as the control.

  Result (best epoch each; 20 epochs, corpus + 150k prose):

  | Arm | melody val CE | style R2 | upper-note CE | s / epoch |
  | --- | --- | --- | --- | --- |
  | **hybrid** | **2.237** | **0.435** | **0.659** | 456 |
  | attention + relative positions | 2.243 | 0.414 | 0.661 | 190 |
  | hybrid + backward pass | 2.248 | 0.410 | 0.668 | 774 |
  | ridge (reference) | | ~0.36 | | |

  The plain hybrid wins narrowly on all three. The backward pass was ahead at epoch 5 (2.250, the best there) but
  overfit sooner with its 20% more parameters. Every arm's style R2 peaks by epoch 4-8 and then decays (to 0.22-0.29
  by epoch 20) while melody CE holds: the prose drags the style head away from the corpus, as the earlier delivery
  predictor found. Attention trains 2.4x faster per epoch.
- **Fixing the style drift (the user: the prose is "a useful pair of training wheels for a model hungry for
  data")**, three arms on the winner, all with the style coordinates (preset means, PCA) fit on the corpus and 2000
  prose lines held out as a second validation set:
  1. prose every epoch (`--style-fit corpus`);
  2. training wheels: prose for epochs 1-14, then the corpus alone (`--distill-until 14`);
  3. adaptive mix (the user: "modulate the split to equalize the losses"): per-domain, per-term loss weights,
     w ~ exp(eta (L - best L) / best L) on 1000-line steering sets every 1000 steps (`--adaptive-mix`; group-DRO /
     DoReMi-like).
- **Then (agreed 2026-10-24), in order:**
  1. The winning sentence encoder, predicting s and feeding the melody model, durations and F0Net.
  2. **Learned word codes** (a VQ codebook) in place of the hand-designed level / upper note / snap. Our codes plus
     F0Net already draw the teacher's word levels nearly exactly given the right codes (0.97 / 0.87 / 40 c), but
     within-word shape sits at ~69 c either way: the gestures the hand codes don't name. Objective: reconstruction
     (F0Net redraws the contour from the code) plus predictability (a text-conditioned prior trained with the
     codebook), with the code count capped where render-to-render agreement holds (the shape study: kappa < 0.5
     past ~8 shapes). Without the predictability term the codes would include gestures the teacher doesn't make
     consistently.
  3. **Gumbel-softmax** (straight-through, temperature annealed to hard early) as the training mechanism for 2 and
     for the joint campaign: the F0 and duration losses train the code choices and the sentence encoder. Inference
     always commits to one code: a probability-weighted code brings back the hedge that made F0Net ramp.
- **Later, if the TCN can't reach far enough:** a per-sentence syntax-graph layer (dependency or phrase-bracket
  edges, gather-and-sum). TGCN-BERT's corpus-level graph doesn't transfer (transductive, a classifier).

### 5.8 Committed per-line delivery (2026-10-24): the result
**Diagnosis.** The style regression heads all peaked at R2 ~0.41-0.435 (epoch 6-8) and then overfit, on corpus and
prose alike (corpus-defined coordinates, training wheels, a per-domain loss controller, dropout and a global
"both regress" lever only slowed it). A ridge on the teacher's own pooled PL-BERT features reaches 0.384, so the
ceiling is the target: s comes out of a 5-step diffusion sampler from a fixed noise, cross-attending over PL-BERT,
deterministic in the text but hash-like. A regressed s is the mean of her readings. The user: "There's many
individual ways she can say something but the mean of those is a safe but weak bet."

**Fix: commit, don't hedge, at the line level** (`delivery_codes.py`, `prosody_lm --deliv-codes`). Each line's style
deviation is one of K k-means modes; the melody model is conditioned on the mode (the true one in training; 30% of
batches without it, which train the mode head); at runtime a pass without the mode picks it from text, and every
word is drawn under it. Choosing K (`delivery_k_sweep.py`, held-out): k-means boundaries are stable up to 8 modes
(ARI 0.99), arbitrary past 16 (0.71; 0.38 at 64); the text-predictable information I(code; text) saturates ~1.7 nats
near K = 64; inside 8 coarse modes a 4-way split still holds +0.37 nats. Hence **hierarchical 8 x 4**: the coarse
reading predicted from text, the sub-mode by a head given the coarse one, drawn with a seed from the text
(deterministic, not collapsed to the centre).

| (snap codes, hybrid, training wheels) | true mode | predicted mode (runtime) | no mode | mode accuracy |
| --- | --- | --- | --- | --- |
| no delivery code (best plain hybrid) | | 2.237 | | |
| 16 modes, epoch 20 | 2.188 | 2.265 | 2.250 | 58% |
| 64 modes, epoch 20 | 2.166 | 2.291 | 2.249 | 40% |
| 8 x 4, epoch 10 | 2.196 | 2.298 | 2.265 | coarse 69%, sub 50% |

**By ear (the user, on unseen Arena 2 reasoning lines, 8 x 4 at epoch 10): "these sound incredible ... The loss
doesn't tell the full story."** The committed path scores *worse* on cross-entropy than the hedged model: a likelihood
loss rewards the safe average, which is exactly what sounded weak. Lesson: for line-level delivery, CE against the
teacher is the wrong judge; listening (whole lines, and the same line under different readings) is the measure.

**Not needed (so far):** an adversarial stage. The user worried a discriminator "falls for the same trap I do" (local
cues), and the codes already give mode-seeking at the line level. A discriminator would only have a job if committed
lines sounded internally mixed, and then only on the discrete word-code sequence (never audio), given the delivery
code. On the coarse code itself it would be redundant: one categorical choice is learned exactly by its CE head.

## 6. How it is evaluated
- **Word melody** (`eval_prosody_lm`): per-line correlation of word levels with the teacher's, fraction of
  word-to-word moves in the right direction, error with each line's offset removed, move spread. Ceiling: the
  teacher against itself.
- **Voice quality** (`voice_quality`): WORLD analysis per preset of the teacher, the decoder on teacher features,
  and the full student: band aperiodicity (0-1, 1-2.5, 2.5-5, 5-11 kHz), spectral tilt, H1-H2.
- **Decoder:** log-mel L1 on 40 held-out lines (noisy under the GAN; listening decides).
- **Stage 1:** log-duration error, F0 cents, voicing accuracy, per-utterance spread.
- **Listening pages** for the user, who has the final say: by-ear verdicts have repeatedly overruled losses.

## 7. Open questions
- Does the harmonic-plus-noise head hold up after training, and by ear? (Refined F0 helps on teacher contours;
  the full student waits on the runtime-input fine-tune.)
- How much are the teacher's text latents worth to the melody model (5.7's gate)?
- Snaps are under-picked by the melody model: calibrate the class bias, sample, or merge the fast classes.
- Per-line delivery on the device needs per-utterance FiLM coefficients written into the KPU layers. Worth it only
  if delivery prediction improves.
- PhonemeNet's size on the K210 (1.1M parameters as float is ~4.4 MB of the 6 MB SRAM): int8 or fp16 weights.
- The Pi's real-time factor with the 384x16 decoder under load: not yet measured on a Pi.
