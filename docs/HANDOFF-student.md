# Handoff: distillation corpus + compact student (2026-10-15, night; K210 found)

Read first: `docs/SPEC.md` (the student spec, incl. the int8 output strategy and style presets),
`docs/student-smoke-test.md`, `tools/corpus/README.md`. Older context: `docs/HANDOFF.md`,
`docs/HANDOFF-corpus.md`. Branch `tts-retraining`, everything committed locally, **not pushed** (no GitHub
credentials on this machine; the user pushes: `git -C ~/machine-learning/tts/glados-tts push origin tts-retraining`).

## Environment
- conda `glados` (Python 3.14, torch 2.14.1+cu126): everything, including StyleTTS2. `nncase-k210`
  (Python 3.10, nncase 1.9.0, the last K210-capable release): only `tools/student/k210_compile.py`.
- GPU: always `sudo -n nvidia-smi -lgc 0,1600` before GPU work (the user's cap). 3090, 24 GB.
- Big data lives on the HDD: `corpus_work` is a symlink to `~/hdd/machine-learning/tts/corpus_work`.
- Usage: the user watches token use. Use Sonnet subagents for bulk text reading, at most a few; LLM corpus
  generation uses `prose-llm` (Sonnet 5.5 via `claude -p`, thinking off, 80 lines/call).
- Review page for the user (phone): https://claude.ai/artifact/QgduxPArbaT3t9aTpvfNy5 (db capability;
  picks in collection `picks`). Built by a scratchpad script (`make_page.py`) from
  `corpus/hawaiian_review/review.json` + ogg clips; the scratchpad is gone after a clear, so rebuild the page
  generator if needed (it renders review.json groups: question, lines, systems -> clips with audio + phonemes).

## Teacher (decided)
StyleTTS2 GLaDOS fine-tune epoch 80 (`../StyleTTS2/Models/GLaDOS/epoch_2nd_00079.pth`), espeak-ng IPA
frontend (`tools/corpus/frontend.py`), alpha 0 (timbre frozen to the reference) / beta 0.7.
Hawaiian (all from the user's listening picks, defaults in code): ʻokina as a word break; stressed e as "ay";
all-stress marking; flat stress only for reduplicated endings (Kamehameha); "va" for w before a plain a;
unmarked known words read as their marked form; dictionary stress tables, Parker first
(`corpus_work/hawaiian_dict_tables`, git-ignored; Pukui & Elbert is local-only, never push derived data);
render duration shaping: Hawaiian words x1.15, word before x0.9, gap after x0.6, vowel after ʻokina x1.7.

## Corpus state
- `corpus_work/render/`: 34,975 clips (random diffusion noise, P2 reference), 31,130 kept
  (`render/keep.txt`, from `tools/corpus/rescore.py`: normalized CER, numbers/Hawaiian excluded).
- Style slice: 8,975 clips (`_s{cluster}` suffix), 8,603 kept (`render_styles/keep.txt`).
- **Tone-preset corpus (the one to train on next):** manifest `manifests/presets.jsonl` (31,952 rows,
  `_p{preset}` suffix), split into `presets_train.jsonl` / `presets_eval.jsonl` (476 eval rows). Done:
  filtered + rescored, `corpus_work/render_presets/keep.txt` keeps 28,352/31,952 (88.7%, 42.2 h). Drops:
  cer 2613, rate 429, pitch_level 383, pitch_spread 244, speaker 217, pause 47. Weakest categories:
  vocoder_stress 67%, simple 71%, place_names 76%, books 82%, numbers 84%. Wavs live in `render/wav/`.
- Presets: sarcasm, announcer, deadpan, taunt, rant = clusters 0, 2, 1, 4, 5 of the k-means (k=6) on the
  prosodic half of the real lines' styles (`~/hdd/machine-learning/tts/style_clusters/`: real_styles.npz,
  clustering.npz with `centroids_full`, preset_seeds.json with each cluster's fixed noise seed, clusters.tsv).
  Sarcasm/announcer are distinct; taunt/rant weak; deadpan absorbs the old "quick blurt" cluster. User:
  "mostly alright", she is mostly deadpan. Runtime choice: the agent tags each message; nav events map to
  presets; fallback a small local LLM as a single-token classifier (prompt in SPEC.md).
- Phonemizers (deep-phonemizer, espeak-style IPA): `~/hdd/machine-learning/tts/g2p/{public,full}`
  (public = open data only; full adds Pukui & Elbert, local only). Held-out English word accuracy ~99%.

## Student state
- Code: `tools/student/model.py` (PhonemeNet, F0Net, DecoderNet, SpectralHead, RepDW reparameterizable
  blocks, StyleProj, smooth_f0 = 7-tap log-F0 + 5-frame voicing, picked by ear), `data.py`,
  `train_predictors.py` (stage 1), `smoke.py`, `k210_compile.py`.
- K210 fit: F0Net 117 KB + DecoderNet 943 KB kmodels (depthwise-separable + plain chain). Float head on the
  CPU. No board yet (the user will provide a K210 later; no Pi access yet).
- Stage 1 results so far (held-out eval):
  - style-blind (`student/stage1`, best epoch 10): log-dur 0.133, F0 208 cents, voicing 97.5%.
  - conditioned on each clip's own style (`student/stage1_style`): F0 188, dur worse (0.152): the unique
    per-clip style leaks an ID. Teacher vs itself (two random-noise renders): 0.200 / 271 cents, so the
    random teacher capped stage 1 (~0.14 / ~190 floor).
  - **preset-conditioned on the preset corpus (`student/stage1_presets`, 2026-10-15, best = epoch 6 of
    25):** log-dur **0.125** (best yet, below the old floor), F0 **201 cents** (beats style-blind 208, not
    the per-clip-style 188: 5 centres carry less pitch info), voicing 97.4%. Command:

        python -m tools.student.train_predictors --out ~/hdd/machine-learning/tts/student/stage1_presets \
            --style --preset-centroids ~/hdd/machine-learning/tts/style_clusters/clustering.npz \
            --train presets_train --val presets_eval --keep corpus_work/render_presets/keep.txt --epochs 25

    **Duration overfits hard after epoch 6**: train dur fell 0.12 -> 0.057 while val rose 0.125 -> 0.244.
    F0 flat ~200-210c. (`--keep` adds to `render/keep.txt` internally; the presets' utts only appear in
    `render_presets/keep.txt`.)
  - Samples of epoch 6 (user listening, verdict pending): `student/stage1_presets/samples/`, 15 eval lines,
    3 per preset, `<preset>_<utt>_teacher.wav` (target) vs `_student.wav` (student prosody, teacher
    decoder), `index.tsv` has the text. Made by `python -m tools.student.preview <ckpt> --per-preset 3`
    (new: free-running student durations -> F0Net -> smooth_f0 -> teacher `override`). Ask the user
    what they heard before deciding anything that depends on it.
- **Next step 1 (user asked): re-run stage 1 with regularization** -> `student/stage1_presets_reg`. The
  models have no dropout yet (`model.py`: PhonemeNet, F0Net, StyleProj). Plan: add a `--dropout` flag
  (dropout in the PhonemeNet encoder/duration branch and on F0Net inputs; inference-free, so no K210
  cost), raise AdamW weight decay (currently 1e-4 -> try 1e-2, `--wd` flag), and fewer epochs / earlier
  stop (best was epoch 6; OneCycle over 12 epochs). Optional: token/frame-level SpecAugment-style masking of
  the encoder input. Compare against 0.125 / 201c on the same 432 eval utts; run `preview` on the new best
  so the user can A/B by ear. ~50 s/epoch on the 3090 (capped).
- Then stage 2 (decoder on teacher features, GAN + spectral losses, float head and iSTFT in the graph),
  stage 3 joint, stage 4 QAT (accelerator nets only), per SPEC.md.
- Listening preview trick: `StyleTTS2Teacher.synthesize(..., override={'dur', 'f0', 'energy'})` voices a
  student's prosody with the teacher's decoder (how the user heard "v1"; `tools/student/preview.py`).

## K210 board (new, 2026-10-15)
The user found the board: **Sipeed Maix** (exact model unknown: check the silkscreen / REPL banner; Maix
Bit, Dock or Go are the likely ones), with camera, LCD, SD card slot, WiFi (ESP8285 on Dock/Go) and
probably a microphone (Dock/Go have one; Go also has a speaker amp). Plugged in now: CH340 serial,
`/dev/ttyUSB0` (1a86:7523). The user is **not in the `uucp` group** (Arch's serial group): needs
`sudo usermod -aG uucp r2d2-fish` + re-login, or use sudo for the port. No kflash/mpremote installed yet.

**Flash wear rule (user):** don't wear out the onboard SPI flash. Repeated model writes go to the **SD
card**; flash only firmware, and only a few exploratory flashes. Build a small framework for it:
- Host tool (e.g. `tools/k210/`): push files to the SD card over serial (MaixPy REPL raw paste / chunked
  base64 write; or move the card to a reader), pull samples back (wavs, logs, timings), run a script on the
  board, and a manifest with hashes so unchanged models are not rewritten.
- Board side: MaixPy (MicroPython) firmware (one flash; pick a minimal build with the KPU + audio modules;
  check the version supports nncase 1.x kmodels v5, else a C SDK/`nncase` runtime build), loading kmodels
  from `/sd` with `kpu.load('/sd/...')`, writing outputs to `/sd/out/`. `boot.py`/`main.py` on the SD so
  the board can boot into the demo when plugged into USB.
- First steps: identify the board + current firmware (REPL banner, no flash), check SD works, then decide
  on firmware. Use kflash.py/kflash_gui only for the firmware flash.

**User's fun idea:** the board "springs to life" when plugged into USB, ghost-in-the-machine: GLaDOS voice
+ speech recognition + a tiny conversational model. Be honest about the limits: K210 = 8 MB SRAM (6 MB
general + 2 MB KPU), 400 MHz dual RISC-V; a Claude-class model can't run on it. Options: keyword
spotting / tiny ASR on the KPU (MaixPy has speech-recognition and KWS examples), canned or template GLaDOS
lines plus our TTS student, and real Claude through a host relay over USB serial or WiFi (the ESP8285)
when one is reachable. That's later; the TTS student comes first.

## Open items for the user
- Push the branch. K210 is found (above); a Pi 5 would still help. Listen to the stage-1 samples.
- The user is at the machine until tomorrow (2026-10-16): play wavs locally, no artifact page needed till
  then.
- Pending ideas: more filter shards (CPU-bound), simple-category speaker check on short clips, deep-
  phonemizer 1-3M Pi version, P1 coverage is via the announcer preset (cluster 2 is the Portal 1 cluster).
