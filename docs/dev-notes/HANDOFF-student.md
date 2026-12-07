# Handoff: distillation corpus + compact student (2026-10-15, night; K210 found)

Read first: `docs/ARCHITECTURE-student.md` (the system as it stands, end to end), `docs/SPEC.md` (the student spec, incl. the int8 output strategy and style presets),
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
  - Samples of epoch 6 (user verdict: "they sound great!"): `student/stage1_presets/samples/`, 15 eval lines,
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
(our TTS student on the KPU) + on-board speech recognition / keyword spotting, talking to Claude over
**WiFi** through a compact interface (the board sends recognized text, gets a short reply back, speaks it).
That's later; the TTS student comes first.

## Open items for the user
- Push the branch. K210 is found (above); a Pi 5 would still help. Listen to the stage-1 samples.
- The user is at the machine until tomorrow (2026-10-16): play wavs locally, no artifact page needed till
  then.
- Pending ideas: more filter shards (CPU-bound), simple-category speaker check on short clips, deep-
  phonemizer 1-3M Pi version, P1 coverage is via the announcer preset (cluster 2 is the Portal 1 cluster).

## Update 2026-10-15 late evening
- **Stage 1 regularized** (`student/stage1_presets_reg`, `--dropout 0.2 --wd 1e-2 --epochs 12`): best = last
  epoch, val dur **0.118**, F0 205c, voicing 97.5%; no overfit (still improving). User: "improved in its
  expressiveness slightly, but you can definitely tell it's a smaller model" (note: preview = student prosody
  only, teacher decoder). User's idea: style capacity is the bottleneck -> FiLM.
- **FiLM** (`--film`): per-block gamma/beta from the style, before each activation in F0Net's RepDW blocks and
  PhonemeNet's duration branch; zero-init. `F0Net.fold_film` bakes one preset into the deployed convs
  (exact, 1e-5): one kmodel per preset, no runtime cost. Run: `student/stage1_presets_film` (same settings
  + `--film`), samples in its `samples/`.
- **K210 = Maix Dock (M1/M1W).** Old flash: user's childhood rasterizer (OK to erase). Board bring-up via
  `tools/k210/k210d.py`: holds the serial port (reopen = reset, the Dock wires RTS/DTR to RESET/IO16),
  ISP-loads an image into SRAM (no flash write) and serves raw-REPL exec over `~/.cache/k210d.sock`
  (`python -m tools.k210.client exec file.py`). Boot ROM ISP is 115200 only (~10 KiB/s: 2 MB MaixPy = 196 s).
  MaixPy v0.6.3 (`~/hdd/machine-learning/tts/k210/dl/`) as a throwaway RAM-loaded bench:
  LCD ok, camera OV2640 ok (~23 fps), mic ok (WS 30, BCK 32, DATA 20, left channel; needs >= 32-bit slots,
  MSM261 wants a >= 1 MHz bit clock), speaker amp out on I2S 33/34/35 (no speaker connected yet),
  **SD: ENODEV** (open), WiFi ESP8285 (6/7/8): **antenna not fitted, do not transmit**.
- **MaixPy only runs kmodel V3/V4** (nncase 0.2); our compile uses nncase 1.9 (V5).
- **User: on-device code must be bare-metal Rust (C acceptable), no MicroPython.** MaixPy is bench only.
- Faster link plan: a tiny Rust stage-2 loader (ROM-loaded at 115200 in < 1 s, then switches the UART to
  ~2 Mbaud, receives the image, jumps): first bare-metal Rust program.
- FiLM run result: val metrics identical to the reg run (0.118 / 205c), but the user hears it as **audibly more expressive** -> keep `--film`. Next: adversarial prosody loss (user agreed), Rust firmware stack (plan proposed first).

## Update 2026-10-15 night (session 2)
- **Firmware repo: `~/machine-learning/tts/glados-k210`** (own git repo, Rust, user's choice; plan approved:
  M0 toolchain, M1 hello, M2 boot2, M3 drivers, M4 SD file service, M5 own KPU driver + compiler, M6 TTS
  runtime, M7 ASR/WiFi/Claude). rustup in ~/.rustup (`export PATH=~/.cargo/bin:$PATH`), target
  riscv64gc-unknown-none-elf, svd2rust/form/cargo-binutils installed.
  Done: M0, M1 (hello: cpu 390 MHz after ROM, UARTHS, GPIOHS LED), M2 (boot2 at 0x805F0000 + k210-link:
  2 MB in 14 s at 2 Mbaud, CRC-checked; `k210d --boot2 target/boot2.bin --sram target/x.bin`, or
  `client.py sram x.bin boot2.bin`), M3 started (SPI1 + embedded-sdmmc: card SDHC 7948 MB, 24 MHz,
  read ~1 MB/s, write ~0.2 MB/s, verify ok).
- **SD card:** ex-EdgeTX radio card. Raw image + files backed up in `~/hdd/machine-learning/tts/k210/sd_backup/`
  (GLaDOS voice pack in `files/SOUNDS/en`: EdgeTX standard names, 16-bit mono 32 kHz; the user may want it
  re-voiced with the new model). Reformatted MBR + FAT32 `MAIXSD` with /OUT, /MODELS. Holder is flaky
  (no click, some corrosion): reseat if the card stops answering.
- **Stage-1 spread metrics** (pred/teacher per-utterance spread; `tools/student/eval_ckpt.py`): epoch-6,
  reg, FiLM all have F0 spread **0.71-0.73** (dur ~0.95, energy ~1.0): the flatness is pitch.
- **Adversarial run** (`student/stage1_presets_adv`: FiLM warm start, `--noise 8 --adv 1 --fm 2 --lr 3e-4`):
  F0 spread oscillates 0.72-1.04, dur MAE worsens 0.122 -> 0.178, sample diversity small (~18c). Every epoch
  saved (`epoch_NN.pt`); previews of epochs 4/8/12 in `samples_epNN/`. Judge by ear.

## Update 2026-10-16 early (session 2, cont.)
- **User: DMA wherever possible** (memory saved). Done by DMA: SD (SPI1, ch0: RX-only / TX-only modes,
  bounce buffer via the uncached 0x4000_0000 alias), LCD (SPI0 octal, ch2, 320x240 frame in 10.25 ms), I2S
  mic (ch1) and speaker (ch3). Still polled (TODO): SHA-256 feed (`k210/src/sha256.rs`), UART link.
- **M3 status:** SD ok (SDHC; ~1 MB/s read, ~0.23 MB/s write: per-block CMD17/CMD24 overhead in
  embedded-sdmmc; for model loads read contiguous clusters with multi-block CMD18 in M6). LCD ok;
  **orientation (MADCTL) pending the user's eyes** (`lcdtest` shows 0x60, a key on the console steps
  0x60/0xA0/0x20/0xE0). Audio: PLL2 = 26 MHz*17/9 = 49.111 MHz; mic 15 986 Hz, speaker 23 980 Hz, both
  DMA-timed exactly; mic left channel, top 16 bits of the sign-extended 32-bit word, noise floor ~360 rms,
  wake-up transient in the first ~0.25 s (`~/hdd/machine-learning/tts/k210/mic_test_dma.wav`). No speaker
  attached yet. Streaming audio (circular DMA) needs PLIC interrupts or linked-list DMA: do it in M6.
- **M4 done:** `fsd` firmware + `tools/k210/sdsync.py` (ls/push/pull/hash/rm/mkdir/info, SHA-256 skip of
  unchanged files, 8.3 names only). Push ~77 KB/s (SD write bound), pull ~125 KB/s.
  **CH340 drops board->host bytes at 2 Mbaud** (60 % of 4 KB replies); 1.5 Mbaud is clean, so sdsync uses
  1.5M; boot2 loads (host->board) stay at 2M.
- Daemon: `nohup python -u -m tools.k210.k210d --boot2 <fw>/target/boot2.bin --sram <fw>/target/fsd.bin`
  (log in ~/.cache/k210d.log); `client.py sram x.bin boot2.bin` swaps firmware without restarting.
- GAN stage 1 final: F0 spread ~1.0 (teacher-like) from epoch 8 on, dur MAE 0.167 (worse than 0.118).
  Previews `samples_ep04/08/12` await the user's ears.
- Future (user idea, not now): internet for the board without WiFi via SLIP/PPP over the USB serial link
  (K210 has no USB device controller, so no USB-Ethernet gadget); smoltcp on the board, NAT on the host.
- WiFi antenna: not available yet; nothing needs it before M7.

## Update 2026-10-16 (session 2, M5 start)
- User on the GAN run: "wiggly ... being chased by the adversary": noise-driven wavers in the wrong places.
  Root cause: the preset corpus teacher is deterministic (fixed noise seed per preset), so the noise had
  nothing to model. Replaced by (1) frame position channels into F0Net (`--pos`: in-phoneme, log phoneme
  length, in-word, in-phrase; separators close their segment) and (2) a multi-lag log-F0 difference loss
  (`--shape`, lags 1/3/9). Run `student/stage1_presets_pos` (FiLM warm start, `--shape 3 --lr 5e-4`): dur
  0.113 (best), F0 spread still ~0.72 at epoch 9; samples in its `samples/` for the user's ears.
- LCD MADCTL 0xA0 = upright (user-checked).
- **M5 (KPU) started.** `tools/k210/kpu.py`: nncase-0.2-derived quantizer with our own per-channel symmetric
  weights (zp 128, scale folded into the per-channel BN multiplier; nncase's stretch divides by zero for
  one-signed channels), AI SRAM layout, bit-exact simulator, 12-word encoder; `k210::kpu` runs a layer
  (PLL1 = 398.67 MHz must be enabled, or KPU register accesses stall). `kputest`: 5 layer types (3x3,
  depthwise, 1x1 on a 2-line-wide map, 2 weight loads, 4 ch/line) **bit-exact vs the simulator**, every run.
  Recipes: `~/hdd/machine-learning/tts/k210/ref/{RECIPES,KPU_RECIPE}.md`.
- **Cache rule (bit us):** the D-cache is not coherent with DMA/KPU. k210-rt now zeroes .bss through the
  uncached alias (cached zeroing left dirty lines that evicted over uncached-filled buffers). DMA/KPU
  buffers: CPU touches them only via `dmac::uncached()`. Expect the same between the two cores.
- Next M5 steps: chained layers in AI SRAM; output by DMA (send_data_out, stream format to learn);
  compile the deployed F0Net (folded RepDW + FiLM per preset + position channels) and compare board vs
  PyTorch; the time-folding layout (rows with halos) for long utterances (H 4..256, W 4..512).
- User ideas (future): Super Mario 64 on the K210 (core split logic/render, KPU for upscale/AA), a light
  scheduler/concurrency layer (also for the TTS + Claude client).

## Update 2026-10-16 (session 3, M5 core done)
- **Compiler** (`tools/k210/kpu.py`): FloatLayer chains -> one blob + 12-word layers, ping-pong AI SRAM.
  1-D nets fold time into rows of W frames, halo = number of 3-tap layers (`fold_time`/`unfold_time`, exact
  vs PyTorch on the end-padded input, i.e. what batch padding in training already looks like). Quantization:
  per-channel symmetric weights, **cross-layer equalization** (`equalize_chain`, alpha 1.0) and **per-layer
  empirical bias correction** (`compile_chain(bias_correct=True)`); without these the int8 F0 was 100-650
  cents off, with them 14-21 cents RMSE (~10 median) vs float.
- **F0Net export** (`tools/student/k210_f0net.py ckpt [--bundle ...]`): per preset, RepDW + FiLM + constant
  style channels folded; CPU-side input scales and per-channel output affines (log-F0, voicing logit,
  energy each get their own int8 range). On `stage1_presets_pos/best.pt`, presets_eval: voicing agreement
  >= 99.5 %, energy MAE ~0.02 std. Calibrates on presets_train (rant has only 19 eval lines).
- **Board** (`glados-k210/kpunet`, bundle `net.bin` git-ignored, regenerate with the command above):
  F0Net bit-exact, 1.7 ms (H 4) .. 3.8 ms (H 13 = 728 frames); compile once at a max height, the runtime
  patches H per utterance (`kpu::with_height`). Random DecoderNet-shaped chain (195 -> 256, 12 blocks,
  0.9 MB weights): bit-exact, 44 ms per 730 frames (~175x real time). W 64 vs 128 about the same speed.
- **Hardware vs nncase** (also in `~/hdd/.../k210/ref/KPU_RECIPE.md` section 8): activation segment is
  `v >= start_x`; weight loads must be multiples of 8 bytes; calc_done latches after every layer whatever
  int_en says, so bursts end by streaming the last map out by DMA (`kpu::run_chain_dma`, AI_RX = 22,
  stream is compact C*H*W, FIFO refilled on almost_empty).
- Next: a compiled-net file on the SD card (words + blob + CPU-side scales/affines + max H), loaded by the
  runtime (M6 start). Real DecoderNet needs stage 2 first. Maybe QAT later if 15-20 cents is audible.

## Update 2026-10-16 (session 3, cont.): SD model load, idle, stage 2 started
- K210: `k210::idle()` (wfi) ends every firmware; fsd still polls the UART while serving. kpunet loads a
  compiled net from `/MODELS/F0DEAD.KPN` (currently the sarcasm F0Net bundle, 631 KB in 661 ms), else its
  built-in copy: 3/3 bit-exact. Board unplugged by the user overnight; restart k210d when it is back.
- **Stage 2 running** (`tools/student/train_decoder.py`, out `~/hdd/machine-learning/tts/student/stage2`,
  log `train.out` / `log.jsonl`): Pi config (24 kHz, hop 256), DecoderNet 256 ch x 12 RepDW blocks +
  SpectralHead; frozen stage-1 PhonemeNet (stage1_presets_pos) with teacher durations, teacher F0 (unvoiced
  gaps interpolated) / voicing (+-4 logit) / energy through smooth_f0. Mel L1 at 3 resolutions (x15
  each); GAN from step 5000 (MPD 2/3/5/7/11 + MRD, LSGAN, feature matching x2; `tools/student/disc.py`,
  bf16 discriminators). 1 s crops, batch 16, lr 2e-4 halving per 100k, 200k steps at ~2 steps/s with GAN
  (GPU-bound at the 1600 MHz cap, checked: not the CPU/PCIe). Samples every 5k steps in
  `samples/step_NNNNNN/` next to `samples/teacher/`. Audio cache (int16, 24 kHz) in
  `~/hdd/machine-learning/tts/student/cache/`. Resumes from latest.pt if restarted with the same command.
- Then: stage 3 (student durations + F0), and the K210 variant (16 kHz, hop 128) via --sr/--hop.
- 2026-10-16 morning: user heard steps 5k/30k/70k (review page https://claude.ai/artifact/MXDhGcGuhFWFU8ua46sZVe,
  built from samples by a scratchpad script): buzz, improving with steps; wants a bigger vocoder (Pi for sure,
  K210 if it fits). Plan: 384 ch x 16 blocks shared (K210: 2.5 MB weights, RF 33 frames, ~120 ms KPU per
  730 frames); Pi-only 512+ later if its RTF allows. 512 is too tight on the K210 once PhonemeNet (~4 MB as
  f32, needs int8/fp16 on the CPU) shares the 6 MB SRAM. `~/hdd/.../student/switch_to_384x16.sh` stops the
  256x12 baseline at step 100k (resumable) and starts `stage2_384x16`; compare at matched steps.
- Baseline 256x12 stopped at step 100k (resumable, `stage2/latest.pt`). **Running: `stage2_384x16`**, started
  by `~/hdd/.../student/run_384x16.sh` (--expand from the baseline, GAN from step 1000): mel 1.77 at step 200
  -> 1.55 by 1000. Note: pkill -f with a pattern in your own command line kills your own shell; launch and
  stop runs through script files.
- **ASR design draft: `docs/ASR-SPEC.md`** (QuartzNet-style CTC, 256 x 24 RepDW, 50 frames/s, (a? b?)
  alternatives from the beam N-best, word-list biasing, KWS for wake). Open questions there for the user.

## Update 2026-10-22 (session 4): 384x16 finished; first full-student renders
- `stage2_384x16` ran to 200k (2026-10-17): val mel 1.667 at 100k, 1.690 at 200k (256x12 baseline: 1.953 at
  100k). Mel alone doesn't settle it with the GAN on; the user listens.
- **New: `tools/student/full_student.py`**: the whole student with nothing from the teacher (stage-1
  PhonemeNet durations, F0Net through smooth_f0 as at runtime, the stage-2 decoder): what the device will
  run. Writes `<decoder dir>/samples/full_student/`. On the 6 stage-2 sample lines it is ~8% faster than the
  teacher overall; levels match (RMS 0.237 vs 0.240).
- Listening page (teacher / 256x12 100k / 384x16 100k / 384x16 200k / full student with each decoder):
  https://claude.ai/artifact/BWgefLpaib99afJjPDRNfE
- Note for stage 3: the decoder was trained on the teacher's F0 features (log-F0 interpolated across unvoiced
  gaps, voicing as a hard +-4 logit); at runtime it gets smooth_f0(F0Net), whose voicing is a soft logit and
  whose log-F0 in unvoiced frames is whatever F0Net says. Fine-tuning the decoder on student prosody (or
  feeding it teacher-style hard voicing) is the obvious first stage-3 step if the full student sounds worse
  than the stage-2 samples.
- **User on the full student (2026-10-22):** teacher-features 384x16 "sounds great"; the full student is
  breathy/raspy ("sore throat") and pitched low. Diagnosis (decoder input ablation at teacher durations,
  mel L1 vs teacher audio, 40 eval lines): teacher 1.690; teacher + student pitch 1.799, + student energy
  1.815, + student **voicing 1.962**; all student 2.089; all student prepared like the teacher's 1.921. The
  decoder only saw hard +-4 voicing; F0Net's soft logits, smoothed, read as partly unvoiced -> breathy. Fix
  without training: `model.decoder_f0e` (hard voicing, log-F0 interpolated over unvoiced, then smooth_f0),
  used by full_student. Pitch (pyin on renders, 24 lines): features agree with audio (-2c); the **decoder
  renders ~30c flat** from the teacher's own F0; prepared F0Net pitch is +16c vs the teacher's; renders -45c.
  full_student adds +45c (stopgap); still ~-67c on the 6 page lines: the decoder follows pitch loosely.
- Stage 3 plan: (1) fine-tune the decoder so it tracks its F0 input (and on student-style inputs);
  (2) the user's idea: a per-channel, per-frame "which is the teacher's" discriminator on decoder inputs
  where segments of each channel are swapped between student and teacher (ELECTRA-style), as F0Net's
  adversarial loss: local feedback instead of the stage-1 whole-contour GAN that went "wiggly". Smooth both
  sides identically before the discriminator, or it learns teacher micro-jitter and teaches wiggle.

### Dryness test (2026-10-22, session 4, later)

The full student ("fixed" recipe) re-rendered with teacher contours warped token by token onto the student's
durations (scratch script, not committed). Listening verdict: the take with **teacher energy only** sounds the least dry
of the modified students, so the remaining dryness is mostly F0Net's energy contour, not decoder capacity.
Over 60 val lines (both sides smoothed, in decoder units) the student energy is close in aggregate: std 1.058 vs 1.064,
corr 0.98, rms error 0.21. The error sits in the quiet frames: teacher-energy bottom quartile rms 0.27-0.34 with
bias +0.05 (the student fills in the dips), top half rms 0.08-0.12; token ends rms 0.28 vs starts 0.16; unvoiced 0.30 vs
voiced 0.18. In other words the student smears the loudness dips at transitions and unvoiced stretches. A per-frame
energy channel in the swap discriminator targets exactly this; the decoder fine-tune on student-style inputs may also
absorb some of it.

### Stage 3a: swap discriminator, and why energy needs the decoder instead (2026-10-22, session 4)

`tools/student/train_swapd.py` fine-tunes F0Net only (PhonemeNet/StyleProj frozen) against a per-channel,
per-frame discriminator over the decoder-input contours (teacher-voiced interpolation, straight-through hard
voicing, smooth_f0) where each channel is a patchwork of teacher and student segments (25% all-student).
Runs (6 epochs, ~3 min each), val vs stage-1 best (f0 206c, spread 0.74, energy MAE 0.101):
- adv 0.3: f0 212c, spread 0.92, energy 0.094 (`stage3_swapd_a03`)
- adv 1.0: ep3 220c/0.98, ep6 230c/0.99 (`stage3_swapd_a10`)
The D only learns pitch: voicing/energy accuracy sits at the label prior (~0.62). A D-only probe on the frozen
baseline: AUC pitch 0.90-0.99, voicing ~0.5, energy 0.50 (128 wide, lr 2e-4) / 0.63 and rising (256, lr 1e-3).
The student's energy error is about the same at teacher and student durations (rms 0.196 vs 0.211, decoder
units, 60 lines), so not a timing problem. Reading: the teacher's measured energy carries detail of its actual
recording (breath/sibilant level) that no predictor from text has, and the stage-2 decoder learned to read voice
quality off it; predicted energy -> averaged timbre -> "dry". Fix on the decoder side:
`train_decoder.py --finetune <stage2 latest.pt> --student-energy <stage-1 ckpt> --student-p 0.8` (teacher pitch and
voicing kept, so it does not learn to ignore its pitch input). Running: `stage2_384x16_ft_energy`, lr 5e-5, 30k
steps, val on student energy (step 0: val mel 1.815, vs 1.690 on teacher energy). Queued: strong-D swap run
(`stage3_swapd_strong`, D 256 wide, lr 1e-3, energy weight 2).
Strong-D run stopped after 2 epochs: val D energy accuracy still at the prior (0.613), pitch D accuracy 0.88 and
pitch spread stuck at 0.70 (the D wins on pitch, the generator gets no usable signal). Energy is not a GAN problem.

### Notes, glides and move size (2026-10-22, session 4, evening)

User's observation: GLaDOS's pitch moves in discrete notes joined by glissandi; treat it as motion control.
Measured (`tools/student/notes.py` docstring has the numbers): the teacher's F0 is ~2/3 plateaus (+-20 c, median
85 ms) with ~50 ms glides; levels are NOT on a semitone grid. smooth_f0's Hann costs the teacher little (rise 53 ->
64 ms); the problem is F0Net undershooting: only ~half its note moves reach 90%. And the teacher's notes are loose:
the same line at 0.9x/1.1x speed changes per-token pitch moves by ~47 c (offset-removed per-token pitch ~70 c),
so the L1 average shrinks moves to 0.65 of the teacher's.

Per-token metrics on the contour the decoder gets (tokpitch, 432 val lines; teacher-vs-teacher ~47 c, 1.0):
baseline 79 c / move size 0.65; taps+note loss ep3 77 c / 0.72; swap a0.3 ep1 90 c / 1.00; taps+note+spread+swap0.3
ep2 101 c / 1.37 (overshoots; the swap D outweighs spread_loss).
New: notes.note_smooth (adaptive bilateral smoother, jitter-calibrated), TapHead/apply_taps (learned per-frame taps,
`train_swapd --taps`), note_loss (`--note`), spread_loss (`--spread`), DataLoader workers in train_swapd,
full_student `--pitch adaptive` and learned taps. Decoder FT on student energy: val mel 1.672 @5k, 1.619 @10k.
Listening page v7 compares pitch variants through the FT 10k decoder.

### Word melody as notes + learned shapes (2026-10-22, session 4, night)

- Teacher self-consistency at word level (0.9x vs 1.0x renders): level |diff| 80 c, same 50 c bin 21%; pattern: corr
  0.92, move direction 0.82, offset-removed 65 c, move spread 1.03 (eval_prosody_lm --teacher).
- prosody_lm (tiny RWKV, sentence prefill) on 50 c word levels, epoch 5: AR free-running drifts (corr 0.76, spread
  1.19); non-AR corr 0.84, direction 0.73, 90 c, spread 0.99. Scheduled sampling (--ss) and a HART-style hybrid
  (--arch hybrid, RWKV + bidirectional attention, non-AR) queued.
- Oracle F0Net with the teacher's word levels: note level 109 -> 81 c, note interval 91 -> 80 c, phoneme moves
  unchanged (79 c, size 0.69): levels place words, not the motion inside them.
- shape_codes.py (the user's "mutate the baseline tokens"): split tree on DCT shape coefficients, CCA split
  direction, accept on render-to-render kappa + held-out text-probe gain. Cut at 8 (variance 0.56, kappa 0.57,
  probe gain 0.37 nats/word; past 8 kappa < 0.5): flat 41%, gentle fall 16%, early fall 15%, gentle rise 14%, late
  fall 6%, scoop 4%, big scoop (-665 c up to the note) 2.6%, dip-and-return 0.3%. Text-prior reassignment is off in
  practice: even lam 0.05 moved a third of words (and replicate agreement rises trivially, renders share the text).
  codes_level50_shape8.pkl; F0Net oracle with level + shape running (stage3_levelshape_oracle).
- Decoder FT on student energy: val mel 1.615 @20k (best), 1.644 @25k.

### The within-preset delivery latent (2026-10-22, session 4, late)

Presets are deterministic in text (fixed centre + noise seed), but the teacher's prosodic style half is 0.7 x a
diffusion sample conditioned on BERT(text): it varies per line (~27% of its norm within a preset) and the student
(preset centre only) never sees it. Diagnostic: the hybrid melody model given the clip's own style: val CE 2.36 ->
1.84, pattern corr 0.85 -> 0.90, direction 0.74 -> 0.78, offset-removed 87 -> 63 c (teacher vs itself: 0.92 / 0.82 /
65 c). It is predictable from the student's own features: ridge from the line's mean phoneme-encoder features +
preset, held-out R2 0.75 (top PCs 0.96, 0.91). train_swapd --style-source {clip,pred} feeds a per-line style into
F0Net's FiLM / style channels through a trainable copy of StyleProj (the encoder, and so the decoder's input, keeps
the preset centre); prosody_lm --pred-style uses the predicted delivery. Prosody-only distillation of 60k Gutenberg
lines (render --prosody-only) queued; it also gives 60k more (text, style) pairs for the delivery predictor.
- Device note (user, 2026-10-22: we own the KPU driver and its format isn't fixed): per-sentence FiLM for F0Net
  needs its FiLM'd layers' per-channel scale/bias refreshed per utterance (a few hundred values from the delivery
  vector, computed on the CPU) instead of folding one preset's FiLM into the weights. Either a driver call to rewrite
  a layer's BN coefficients or a FiLM slot in the layer format. Specify once listening confirms the delivery helps.

### RESUME (2026-10-22, end of session 4) -- jobs running detached, decisions pending

Running (nohup/setsid, logs in each out dir's train.out):
- Prosody-only distillation render, 60k Gutenberg lines: `corpus_work/render_distill/feat` (shards 0/2, 1/2;
  logs corpus_work/render_distill_{0,1}.log; resumable, skips done). ~15k done at restart. Next: level codes
  (prosody_codes --mode level with the same preset medians) + retrain melody models on corpus + distill.
- prosody_lm_level_{hybrid,rwkv}_deliv: melody models with the delivery head (user's idea: delivery read from the
  sentence state after prefill, supervised by the teacher's per-line style; to feed F0Net FiLM with word codes).
- stage3_style_pred: F0Net with ridge-predicted per-line style in FiLM (clip-style upper bound: words corr 0.88 /
  dir 0.76 / offset 75 c / spread 0.81 vs baseline 0.86 / 0.75 / 84 / 0.77: FiLM alone helps a little).
Pending with the user:
- Listening page v12 (https://claude.ai/artifact/BWgefLpaib99afJjPDRNfE): FT 20k, word-level stretch 1.3/1.5,
  melody models (RWKV, hybrid). Decoder FT best = step_020000.pt (val mel 1.615; 30k drifted to 1.771).
- Next formulations proposed: (1) CRF over word levels on the hybrid encoder (joint Viterbi, no AR drift),
  (2) nearest-neighbour melody retrieval (deliberate by construction), (3) Fujisaki-style phrase + accent commands
  (2nd-order filtered steps = notes and glides), (4) mask-predict refinement, (5) word-sequence discriminator.
  User: "brute forcing an architecture is a valid path"; awaiting go on (1)+(2).
- Results so far (unseen lines, word-level pattern vs teacher; teacher vs itself 0.92 / 0.82 / 65 c / 1.03):
  stretched baseline 0.86 / 0.75 / 89 / 1.00; hybrid 0.85 / 0.74 / 87 / 1.00; hybrid + clip delivery 0.90 /
  0.78 / 63 / 0.99; AR drifts (0.76); scheduled sampling still drifts (0.80, spread 1.29; stopped at epoch ~13).

**Update (end of session 4, GPU handed back to the user):**
- Distillation render STOPPED at 23,976 / 60,000 lines (resumable; rerun the same render command for shards 0/2 and
  1/2 with `--prosody-only`, it skips done files). Then: level codes for them (prosody_codes --mode level, same
  preset medians; needs the distill manifest added to its inputs), retrain melody models on corpus + distill.
- prosody_lm_level_hybrid_deliv (delivery head) done: pattern 0.86 / 0.73 / 87 c / 0.96, delivery R2 0.356 (= ridge):
  no gain on codes; data-limited. prosody_lm_level_rwkv_deliv stopped at epoch 6 (no resume; retrain if wanted).
- prosody_lm_level_hybrid_crf (hybrid + WordCRF + delivery, trained on CPU, ~71 s/epoch): was finishing at handoff;
  score with `python -m tools.student.eval_prosody_lm <dir>/best.pt --device cpu`.
- melody_retrieval baseline: corr 0.50 / direction 0.54 (retrieved melodies put moves on the wrong words): dropped.
- The user allows overnight GPU batches; ask before starting anything on the GPU (Strata shares it).

## Update 2026-10-23 (session 5, overnight: whole GPU free, user's clock cap 1200 MHz, do not change it)
- SSD is ~95% full (23 GB free): write everything to ~/hdd.
- **Distillation render finished**: 59,996 / 60,000 lines in `corpus_work/render_distill/feat` (4 shards; ~22 lines/s in
  total at 1200 MHz). Launcher `~/hdd/.../student/run_distill4.sh`.
- Codes: `prosody_codes --mode level --distill` -> `codes_level50_distill.pkl` (same preset medians and bins as
  codes_level50, so the level-conditioned F0Net `stage3_level_oracle/epoch_04.pt` reads them unchanged).
  `prosody_lm --distill` adds those lines to training; validation is still presets_eval.
- **Melody with distillation data** (`prosody_lm_level_hybrid_distill`, hybrid, 20 epochs, best epoch 14): val CE
  2.270 (corpus-only 2.375); pattern corr **0.87** / direction **0.76** / offset-removed **81 c** / spread 0.96 (corpus
  only 0.85 / 0.74 / 87 / 1.00; teacher vs itself 0.92 / 0.82 / 65 / 1.03). The best melody model so far.
- Also launched by `run_melody_distill.sh`: `prosody_lm_level_hybrid_crf_distill` (CRF + delivery head), and
  `prosody_lm_level_hybrid_big_distill` (d 256, 4 layers, hidden 512; epoch 4 val CE 2.298). Score with eval_prosody_lm.
- Old CRF (corpus only) scored: 0.84 / 0.71 / 90 c / 0.95, no better than the hybrid.
- **Delivery predictor** (`tools/student/delivery_pred.py`, out `delivery_pred/`): val R2 of the 128-d within-preset
  deviation: ridge 0.365 (the "0.75" in session 4 was another measure), attention-pooled net **0.412** (corpus);
  adding the distill lines does not help (ridge 0.361, net 0.35 then collapses): Gutenberg prose sits elsewhere in
  style space. Keep delivery prediction on corpus data.
- **K210 decoder**: `stage2_k210_16k` (16 kHz, hop 128, seg 125, 384x16), fine-tuned from the 24 kHz FT-energy
  generator (step 20k) + its 30k discriminators (`stage2_384x16_ft_energy/merged_g20k_d30k.pt`), student energy p 0.8,
  lr 1e-4, 100k steps (~2 steps/s, ~14 h). Val mel 3.35 at step 0 -> 1.707 @5k -> 1.819 @10k (GAN swing; listen).
  Launcher `run_k210_16k.sh`; resumes from latest.pt.
- Listening page (teacher / no melody model / corpus melody / distill melody, 12 lines):
  https://claude.ai/artifact/6S8qxnpKgSsvC3M3rxJr7r; wavs in `~/hdd/.../student/listen_distill/`.
- **User on the distill melody page (2026-10-23): "so much better ... the difference in quality from before is
  shocking."** But the announcer preset (`_p1`, cluster 2) "doesn't sound quite like Portal 1 GLaDOS". Asked whether
  the teacher's announcer takes miss it too (preset problem -> a dedicated P1 preset from the real P1 lines' style
  centre, maybe quantized word levels / short glides) or only the student's.
- **User: the P1 gap is the student's, decoder side: "a bit more grit ... P1 has less body and a purer tone".**
  `tools/student/voice_quality.py` (WORLD: D4C band aperiodicity, envelope tilt, H1-H2; teacher / decoder on teacher
  features / full student, 20 eval lines per preset, out `voice_quality_ft20k/`): the student equals the decoder on
  teacher features, so it is the decoder. It adds ~0.9 dB aperiodicity at 2.5-5 kHz on every preset and halves the
  teacher's per-preset spread (teacher -4.73 .. -6.70 dB, decoder -4.77 .. -5.78); announcer is the teacher's purest,
  so it loses most. Cause: the decoder never saw the preset (only encoder features + contours).
- **Decoder FiLM** (`DecoderNet(film=hidden)`, `train_decoder --dec-film 128`): per-block FiLM from the 256-d preset
  style, zero-init (bit-identical at step 0), `fold_film` per preset exact (4e-6). Run `stage2_384x16_film`
  (`run_ft_film.sh`: from merged_g20k_d30k, lr 5e-5, 30k steps, student energy 0.8); step-0 val mel 1.615.
  Re-run voice_quality on it to check the announcer's 2.5-5 kHz aperiodicity moves toward -6.7.
- User asked about feeding the decoder the per-line (delivery) style like F0Net: the teacher's acoustic style half is
  constant per preset (within-preset std exactly 0; StyleTTS2's decoder sees only that half), so per-line delivery
  reaches the teacher's audio only through dur/F0/energy, which the decoder already gets. Preset FiLM carries what the
  teacher's decoder has; per-line FiLM is a cheap follow-up (needs per-utterance KPU coefficient refresh on device).
- Melody variants on 88k lines: CRF+delivery 0.87 / 0.74 / 82 c / 0.93; big (d256, 4 layers) 0.88 / 0.75 / 81 c /
  0.99: same as the plain hybrid, so data is the lever. Rendering all 150k Gutenberg candidates
  (`run_distill_all.sh`, manifest `distill_books_all`; prosody_codes/prosody_lm `--distill-manifest distill_books_all`).
- K210 16 kHz decoder: val mel 1.617 @35k, 1.791 @40k (swinging).

### bf16 trial (2026-10-23, GeForce 3090 at 1200 MHz, stock driver)
- `--bf16` (autocast around dec+head) is **slower** here: K210 run 200-230 s / 200 steps fp32 -> ~281 s bf16; FiLM run
  ~307 s -> ~286-293 s (within noise of contention). Depthwise convs gain nothing from tensor cores and pay the casts.
- FiLM run went NaN within 200 steps of switching to bf16 (GAN losses). Reverted both runs to fp32; FiLM restored from
  `stage2_384x16_film/snap_010000.pt` (NaN checkpoint kept as `nan_bf16_latest.pt.bad`), K210 resumed at 60k.
- Telemetry while compute-bound: SM 100 %, memory bandwidth ~20 %, ~168 W of 420 W, no throttle flags: the clock cap
  is the only limiter. Re-test bf16 after the user's reboot (datacenter-bf16 tweak) with `bench_bf16.sh` on an idle GPU,
  but expect little for this model; if used, keep the discriminator/losses in fp32.

### Decoder FiLM at 10k steps (voice_quality, ap 2.5-5 kHz dB; teacher / dec_tf FT20k / dec_tf FiLM10k)
sarcasm -5.80/-4.77/-4.95, announcer -6.70/-5.78/-5.78, deadpan -5.94/-5.15/-5.11, taunt -5.94/-5.03/-5.21,
rant -4.73/-4.81/-4.37. Per-preset spread widened (1.0 -> 1.4 dB; teacher 2.0) but the announcer gap (~0.9 dB) has
not moved yet. Re-check at 20k/30k.
- User note: the tweak also doubles **TF32** and speeds up **FP16** a lot. train_decoder already sets
  `allow_tf32` for matmul and cuDNN, so the current "fp32" runs may get faster after the reboot with no code change.
  After the reboot, bench TF32 / fp16 / bf16 (matmul_bench.py) and try fp16 autocast + GradScaler for the decoder.

### Decoder FiLM at 20k + 150k melody retrain started
- voice_quality FiLM 20k, ap 2.5-5 kHz dB (teacher / dec_tf): sarcasm -5.80/-4.87, announcer -6.70/-5.71,
  deadpan -5.94/-5.34, taunt -5.94/-5.26, rant -4.73/-4.48. Announcer barely moved (-5.78 at FT20k). The excess is a
  roughly uniform ~0.6-1.0 dB on every preset, so per-preset FiLM can't remove it; it is a decoder-wide bias (losses /
  phase), most audible on P1 because the teacher's P1 is the purest. Listening page (teacher / FT20k / FiLM20k /
  student): https://claude.ai/artifact/EV4opUZiAWVf8jNrEV1B1P. Candidate fix: a fine-resolution (harmonic-resolving)
  log-magnitude STFT loss, to penalise noise between harmonics.
- 90k extra distill lines rendered (render_distill now 150,239). codes_level50_distill_all: 3.10M voiced words, 49 bins,
  0 clipped. run_melody_distill_all.sh trains hybrid + hybrid big on 178,159 lines.

### Harmonic-plus-noise head (`--hn`, session 5)
- Diagnosis: both StyleTTS2 decoders (Modules/istftnet.py, hifigan.py) get an F0-driven harmonic source (SineGen);
  the student's SpectralHead invents (cos, sin) phase per frame at hop 256, and frame-to-frame phase error is noise
  between harmonics: the uniform ~0.8 dB aperiodicity excess.
- model.harmonic_source: band-limited sum of all harmonics (closed form, 3 sines/sample) from the decoder's F0 input.
  model.hn_glue: Y = M (sqrt(h) r S/|S| + sqrt(1-h) u), h = (1 - sigmoid(gate)) * |S|/(|S|+1); S = STFT of the source,
  r = head's phase correction, u = random phasors. SpectralHead(hn_sr=sr) has 4 x bins outputs; load_plain() starts it
  from a plain head (phase correction identity, gate sigmoid(-2)).
- Checks (CPU): teacher magnitudes + source phase give ap_2.5-5k -9.8..-11.8 dB vs the teacher audio's ~-7.4 (random
  phase -3.5), so the source sits on the teacher's harmonics. FT20k decoder + hn head before training: ap -7.90 vs
  -6.36 plain, mel 1.89 vs 1.54 (head untrained).
- run_hn.sh (30k, lr 1e-4, from merged_g20k_d30k, no FiLM) starts after the FiLM run via after_film_hn.sh, with
  voice_quality at 5k/10k into voice_quality_hn{5,10}k.
- Device: excitation = 3 sines/sample + one FFT per frame + random phasors, on the CPU (Pi) / CPU + FFT unit (K210).
- Melody on corpus + 150k distill lines (eval_prosody_lm, pattern corr / direction / offset-removed err / spread):
  hybrid_distill_all (epoch 16, val CE 2.228) 0.89 / 0.77 / 76 c / 0.98; big (epoch 8, 2.221, then overfit; stopped at
  epoch 13) 0.88 / 0.77 / 78 c / 1.00; 60k hybrid_distill 0.87 / 0.76 / 81 c / 0.96. Data still the lever; size isn't.
  Use prosody_lm_level_hybrid_distill_all/best.pt.

### TuneNet in the full student (2026-10-26)
- `tools/student/tune_net.py` (bb52b2d): learned A440 pitch corrector, F0Net contour + frame phonemes -> bounded cents
  correction, trained on relabel pairs against the teacher's measured pitch. Use `student/tune_net/best.pt` (step 4000;
  later steps overfit). Held out: 39.3 -> 29.7 c error vs teacher, grid R 0.44 (teacher 0.33).
- Blind A/B (user, 8 fresh lines, relabel decoder snap_10k): **TuneNet 4 / measured pitch 3 / same 1**, and **8-0 over
  the hand corrector** (which lost 0-7 to measured). Pitch side is done; the remaining gap to the teacher is the decoder.
- `full_student.py` now runs TuneNet by default as the last step on the contour (`--tune none` to skip). It sees the
  cents-0 decoder_f0e contour it trained on; any `--cents` offset is added after it. `--cents` now defaults to 0 for a
  relabel (`f0e_from_feat`) decoder, 45 otherwise. Check on 4 listen_tune lines, relabel decoder, audio pitch (harvest
  + stonemask, loud voiced frames): grid R 0.206 without, 0.574 with.

### Decoder envelope gap: the teacher normalises over the whole line (2026-10-26)
- Slow envelope error (cepstral lifter 40, 8-frame smoothing, voiced loud frames, 6 bands; scratchpad `arm_env.py`,
  outputs in `~/hdd/.../student/arm_env/`): relabel decoder snap_10k 3.49 train / 3.28 eval dB.
- Null results: the decoder's own trainable PhonemeNet copy (`--train-encoder 0.3`, 5k steps) 3.52 / 3.24; 384x24
  via `--expand` never recovered in 5k (stopped, resumable); dense 384x6 (`--dec-kind dense`, RepVGG, F0/energy
  per block, commit 1da8678) vs RepDW 384x16 from scratch tie at every 10k (40k: 3.73/3.48 vs 3.76/3.46).
- Cause: the teacher's decoder (AdaIN = InstanceNorm1d over the whole utterance, every block). Same inputs, the
  middle half rendered alone vs inside the full line: 2.36 dB slow-envelope change; noise seed alone: 0.24 dB
  (12 eval lines, scratchpad `teacher_crop.py`). A local decoder on 1 s crops can't see it.
- Running: `stage2_dense384x6_norm_hn_relabel` (`--dec-norm`, commit 5c0d24b): per-block masked instance norm over
  the whole line; training runs the decoder on whole padded lines and crops its output. Score at matched steps
  against the dense run above. K210 cost if it works: per-layer line statistics (two passes or a CPU reduction
  between layers) — to design.
- Trainer speed: cudnn.benchmark + fused AdamW, 0.62 -> 0.34 s/step; the 41M discriminators are ~255 ms of it.
  The 3090 BF16 unlock is NOT active yet (initramfs loads `gpu_unlock?` literally; see memory/user notes).

### Data moved to the SSD copy (2026-10-27)
- The ZFS mirror lost a disk (WD100EMAZ dead); until the replacement resilvers, everything reads from the SSD copy
  `~/hdd-backup/machine-learning/tts` via `tools/paths.py` (`DATA`; `GLADOS_DATA` overrides). Old `~/hdd` paths in
  checkpoint configs go through `paths.fix()`. `corpus_work` and `StyleTTS2/Models/GLaDOS` symlinks point there too.
- Per-utterance dirs there are packed (`DIR.pack/`, wavs as FLAC; `tools/student/packed.py`); readers fall back
  from `DIR/x` to the pack. Finished runs' checkpoints there are generator-only (no disc/opt: not resumable);
  the full originals and old StyleTTS2 epochs stay on the HDD. Audio caches default to `/dev/shm/glados-cache`.
- SSD is tight (~46 GB free): keep only latest.pt + best per run. Revert: `GLADOS_DATA=~/hdd/machine-learning/tts`
  (or change the default) and repoint the two symlinks.

### Decoder "chorus" / low metallic sizzle -> spectral head at 2x frame rate (2026-10-27)
- User on the dense vs whole-line-norm A/B (30k): both have a "chorus" effect, and the lower registers sizzle and aren't smooth.
  The slow-envelope score missed it. The whole-line norm only traded low bands (+0.3..0.6 dB worse) against high bands
  (-0.3..0.4 better), stable 20k->30k; run stopped at 48.6k.
- Metric that sees it: harmonic-to-valley ratio per harmonic (`student/arm_env/harm_valley.py`; 2048-pt analysis, refined F0).
  Harmonics 1-4: teacher 24.3-24.7 dB, hop-256 dense decoder 21.9-22.0, plateaued from 30k to 45k (pre-GAN 2.5k: 20.2).
- Swap tests (`arm_env/phase_diag.py`): teacher magnitude through the decoder's phase path 21.0, decoder magnitude with
  teacher phase 22.3, head's phase correction r removed 23.3 (user: "instantaneous", r gives body), r smoothed in time or
  frequency doesn't help. Aperiodicity noise isn't involved (gate closed on voiced harmonics). Cause: per-frame phase
  disagreement at 50% overlap smears energy into the gaps between low harmonics, plus a too-flat M.
- The teacher (HiFiGAN + NSF source, waveform domain) never chooses a phase per frame. Its losses (log-mel spectral
  convergence, 128 mels, 1024/2048/512) are no finer than ours; it adds MSD and a WavLM discriminator.
- Fix: `--head-up 2` (SpectralHead upsamples features x2 + depthwise 3-tap identity init; iSTFT hop 128, 75% overlap).
  The hop-256 head merely interpolated: 27.7 dB (overshoot). Fine-tuned from the dense baseline's latest.pt
  (`run_dense_h128.sh`, lr 1e-4, GAN from step 0): 25.3 at 2.5k-7.5k. Blind A/B on 8 lines, h128 at 10k vs hop-256 at 40k:
  user preferred h128 (line 5 clean "sine" vs "broken up"; faint chorus left on line 2). Hop-256 also improved a lot
  30k->40k. Device cost: head + iSTFT run 2x as often (K210 CPU); measure before porting.
