# On-device speech recognition for the K210 (design draft, 2026-10-16)

A small CTC speech recognizer that runs on the KPU through our own compiler (`tools/k210/kpu.py`), turns
the Dock's microphone into text for the Claude client (M7), and marks the words it is unsure of so Claude
can resolve them from context. Companion to `docs/SPEC.md` (the TTS student); same hardware rules.

## Goals and non-goals

- **Goal:** open-vocabulary English good enough that Claude, told the transcript is noisy, recovers the
  meaning. Strong on the domains the device lives in: navigation (incl. Hawaiian place names), home
  control, conversation with the agent.
- **Goal:** honest uncertainty. Low-confidence words come out as alternatives in the user's format,
  e.g. `turn left at (Hualau? Hula?) Place`, instead of a confident wrong word.
- **Goal:** fits beside the TTS: 1-3 MB of int8 weights, swapped or streamed from flash/SD (see Memory).
- **Non-goal:** Whisper-level dictation. Expected word error on free-form speech is well above Whisper's;
  the design spends its effort on the domains above and on reporting doubt.
- **Non-goal (for now):** other languages. Hawaiian names are handled as English-spelled words plus a
  biasing list (ʻokina dropped in the transcript; the TTS side keeps its own spelling rules).

## Why CTC, and what "ranking" it gives

CTC is deterministic: the same audio always gives the same per-frame probability distribution over
characters (plus a blank). That distribution is the ranking. A prefix beam search over it yields an
N-best list with scores; aligning the N-best hypotheses word by word gives, for each word slot, the
competing spellings and how much probability each holds. Where the top choice holds less than a
threshold (to tune, ~0.7), the transcript shows the slot as `(first? second?)`, at most 3 options.
No language model is needed for that, and it costs only CPU time on a 29-symbol alphabet.

## Model

QuartzNet's recipe (1-D depthwise-separable conv blocks, CTC over characters) reshaped to what the KPU
and our compiler run bit-exact:

| Part | Choice | Why |
|---|---|---|
| Input | 16 kHz mic, 64 log-mel bins, 25 ms window, 10 ms hop, per-utterance mean/var norm (running, for streaming) | QuartzNet's front end; CPU or the K210 FFT unit |
| Frame rate | stack 2 mel frames into 128 channels: 50 frames/s (20 ms) into the net | stride without a strided conv: the KPU's 2-D pooling would mix folded rows |
| Blocks | `RepDWBlock` (depthwise k3 + pointwise 1x1, MobileOne branches folded at export), leaky ReLU | the TTS block; plain chain on the KPU, residual-like when training |
| Size | start at **256 ch x 24 blocks**, ~1.6 M params (1.6 MB int8); ablate 192 x 24 (0.9 M) and 320 x 24 (2.5 M) | KPU-time is trivial; memory sets the ceiling |
| Receptive field | 1 + 2 x 24 = 49 frames, ~1 s | k3-only kernels grow context slowly, so depth buys it (QuartzNet uses 33-87 wide kernels the KPU cannot run) |
| Output | 1x1 to 29 classes (a-z, space, apostrophe, blank) | characters keep the (a? b?) alternatives readable and the biasing simple |
| CPU after the net | log-softmax, prefix beam search (beam ~8) with word-list biasing, alternatives | float, small |

Open design option, only if the 1 s receptive field is too short: one time-downsample by 2 in the middle
(CPU re-packs the folded map between two KPU chains, keeping every other frame), giving 2 s of context at
the same depth. Characters at 25 frames/s are tight for fast speech, so try it only after the plain chain.

## Streaming on the KPU

The TTS time folding (`kpu.fold_time`) already makes each row an independent chunk with a halo of one frame
per 3-tap layer. For ASR the halo is 24 frames (0.48 s) each side, so:

- rows of W = 128 frames (80 new frames + 2 x 24 halo, 1.6 s of audio per row);
- latency after the speaker stops: one halo (~0.5 s) plus the CPU beam search;
- KPU cost at 256 ch x 24 blocks: estimated well under 50 ms per second of audio (the 25-layer 256-ch
  TTS-sized chain ran 730 frames in 44 ms), so it can run continuously while listening.

## Wake, always listening, and turn-taking

Two modes, switchable by voice ("GLaDOS, always listen" / "GLaDOS, stop listening") and by a long press of
the BOOT key:

- **Wake-word mode (default):** a tiny keyword spotter for **"GLaDOS"** (~50-100 KB, resident, KPU or CPU)
  runs on 1 s windows; on a hit, the ASR transcribes from the start of that utterance (a ~1.5 s rolling
  audio buffer is kept so the words right after the name are not lost) until ~0.8 s of silence (energy VAD).
  The BOOT key is push-to-talk.
- **Always listening:** the ASR itself runs continuously (its KPU cost, well under 50 ms per second of
  audio, allows it). Everything stays on the device until it is meant for the agent:
  - transcripts go into a local rolling buffer (the last ~2 minutes of text, RAM only, never written to SD);
  - an utterance is sent to Claude when it contains "GLaDOS" anywhere (not only at the start), or follows
    within ~10 s of GLaDOS speaking (a reply to her);
    the send includes the recent buffer as context, marked as overheard;
  - nothing else leaves the board, so token use stays tied to real exchanges.
  - Later option: a small on-device "is this addressed to me?" classifier on the transcript, if the
    rules miss too much.
- **Hearing herself:** while the TTS plays, the recognizer pauses (or drops what it hears), and resumes
  ~0.3 s after playback ends. Barge-in (interrupting her mid-sentence) needs echo cancellation against
  the known playback signal plus both models resident; left for later.
- **Indicator:** the RGB LED shows the mode (e.g. dim blue in always-listening, bright while sending to
  Claude) so it is never ambiguous whether speech is leaving the device.

## Memory and loading

The ASR and the TTS decoder never run at the same moment (the recognizer pauses while she speaks, also in
always-listening mode). Main SRAM keeps the resident set (firmware, Claude client, F0Net preset,
PhonemeNet int8, KWS, buffers: ~2.5 MB) plus one ~2.5 MB slot that holds either the TTS decoder or the
ASR model; in always-listening mode the ASR is the default occupant and the decoder swaps in to speak, so
the swap time adds to her response latency. Options for filling the slot, cheapest first:

1. SD card with multi-block reads (CMD18 + DMA): ~2.5-3 MB/s at 24 MHz, so ~0.6 s for 1.6 MB.
2. Quad-SPI flash (SPI3): ~12 MB/s at the clock MaixPy uses, more if it goes faster: ~0.1 s.
   Needs the user's OK: flash is for firmware; a model copy would be written once per final model only.
3. Streaming layer by layer from flash or SD while the KPU runs (needs ~2 MB/s for 1 s chunks); then
   neither model has to be resident.

## Training data and recipe

- **General English:** LibriSpeech 960 h (download to the HDD, ~60 GB), plus Common Voice English for
  accents and mic variety.
- **Domain text, spoken by real voices:** the nav / home / agent text the TTS corpus already has. Options
  to give it audio: (a) re-label general audio only (no domain audio); (b) record the user on the Dock mic
  (also the best test set); (c) a multi-speaker TTS. Whisper large-v3 (already in the HF cache) labels
  any unlabeled audio.
- **Mic match:** train with SpecAugment, background noise and room reverb, band-limited and at the Dock
  mic's level and noise floor (measured: ~360 rms floor, wake-up transient in the first 0.25 s); fine-tune
  on a few hundred real Dock recordings.
- **Knowledge distillation:** optional CTC posterior distillation from a large CTC model on the same audio,
  if plain training plateaus.
- **Then:** int8 through `compile_chain` (CLE + bias correction), QAT if the int8 WER gap exceeds ~1
  point, board run bit-exact against the simulator as for F0Net.

## Biasing and the Claude side

- **Word list:** place names from the nav corpus, device and room names, the user's name, GLaDOS vocabulary.
  The beam search gives a bonus to prefixes that are in a trie of the list (shallow fusion without an LM).
  The Claude client can push a short list of expected words per turn (e.g. the options it just offered).
- **System prompt for the agent:** says the text is from a small on-device recognizer, that `(a? b?)`
  marks a word it could not decide between the options shown, that other words can still be wrong in
  sound-alike ways, and to infer from context or ask once when the meaning truly depends on the word.

## Evaluation

| Metric | Set |
|---|---|
| WER, greedy and beam | LibriSpeech test-clean / test-other |
| WER + named-entity accuracy | domain test set: the user's Dock recordings of nav / home / agent lines |
| Alternatives quality | how often the right word is in the (a? b?) set when the top word is wrong; how often a set appears on a word that was right (noise) |
| Task success | Claude's reply to the noisy transcript vs to the true text, judged on a fixed list |
| Speed / memory | KPU ms per second of audio, CPU beam ms, load time per path above |

Report float, int8 accelerator + float CPU, as for the TTS.

## Plan

1. Data: fetch LibriSpeech; mel front end matching the board's (16 kHz, 64 mel).
2. Train the float model on the 3090 (after the TTS stage 2 run, or interleaved; one GPU).
3. CPU decoder: prefix beam search, biasing trie, alternatives; tune the threshold on held-out data.
4. int8 + board: compile, bit-exact check, timing.
5. Domain fine-tune on Dock recordings; "GLaDOS" keyword spotter (positives from the user's recordings
   plus TTS renders of the name in many voices, negatives from LibriSpeech); integrate with the Claude
   client (M7), both listening modes.

## Open questions for the user

Answered (2026-10-16): wake word "GLaDOS"; an always-listening mode too; the user will record a domain
set on the Dock mic later; LibriSpeech downloading to `~/hdd/machine-learning/datasets/librispeech/`;
Common Voice is gated behind accepting Mozilla's terms with an account (user action needed).

- Always listening (user, 2026-10-16): "GLaDOS" anywhere in the utterance is the address rule (so "hey
  GLaDOS" works), plus replies within ~10 s of her speaking; no other patterns. The 2-minute RAM-only
  context buffer is fine.
