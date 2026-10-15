# Handoff: state of the GLaDOS TTS work

Context for picking this up in a new session on the user's desktop, the machine
where the original ForwardTacotron training run was done.

## ⚠️ Before any GPU work: cap the 3090 at 1600 MHz
The desktop's 750 W PSU is too weak for the RTX 3090's power spikes. At stock clocks the
machine can lose power at random under load. **Before running anything on the GPU**
(training, dataset generation, even benchmarks), lock the core clock to at most 1600 MHz:
```console
sudo nvidia-smi -lgc 0,1600          # Windows: same command in an Administrator prompt
nvidia-smi -q -d CLOCK               # verify the cap took effect
```
The lock does **not** survive a reboot, so check it again at the start of every session
and after any crash. If you find it unset, set it before continuing. Remove it with
`sudo nvidia-smi -rgc`. If shutdowns still happen, tell the user rather than retrying.

## Done (all on this branch)
- **ONNX + browser**: `tools/export_onnx.py`, `glados_onnx.py`, `web/` (onnxruntime-web,
  WebGPU with WASM fallback). Default vocoder is `hq`; `lq` was judged too warbly.
- **Text front-end**: phonemizer loaded once; torch>=2.6 fix; Hawaiian place-name rules
  (`utils/text/hawaiian.py`, mirrored in `web/text.js`) and `lexicon.txt` overrides.
- **Distilled vocoder** (`tools/distill/`): NSF student (explicit sine source + small
  filter net + mel->f0 predictor). Speeds measured; not yet trained on a GPU.
- **Synthetic corpus pipeline** (`tools/corpus/`): build_text -> generate (pluggable
  teacher) -> filter (Whisper WER, speaker sim, GLaDOS pitch profile, rate, pauses,
  UTMOS) -> export (ljspeech_multi metadata.csv + wavs, `glados_synth` / `glados_real`
  speakers, NSF data). Tested end to end on CPU with the current model as teacher;
  Whisper/UTMOS paths untested (downloads were blocked in the sandbox).

## Key findings
- ForwardTacotron pitch -> Hz is linear: Hz ~ 30.3*p + 163 (P2), 30.1*p + 167 (P1).
- GLaDOS f0 is narrow (130-210 Hz), smooth, mildly snapped to semitones.
- Model mel: 22050 Hz, hop 256, 80 bins, 0-8000 Hz, slaney, natural log; nothing
  above 8 kHz, so vocoders invent that band (likely part of the harshness at volume).
- The user prefers explicit-pitch models; plan is teacher -> big synthetic corpus ->
  ForwardTacotron trained on GLaDOS only.

## The desktop
- RTX 3090 (24 GB) **capped at 1600 MHz, see above**; 750 W PSU.
- Xeon E5-1680 v2 (8 cores, Ivy Bridge, **no AVX2**), 128 GB RAM. Keep the CPU out of
  training loops (tools/distill already keeps data on the GPU). Use multiprocessing for
  CPU stages (pitch extraction, filtering).
- The original training setup is next to this repo: the as-ideas ForwardTacotron
  checkout in `../ForwardTacotron` (it also has `utils/files.py`, which
  `utils/text/recipes.py` imports).
- **The real GLaDOS datasets (audio + transcriptions) are in `../ForwardTacotron/datasets`.**
  Look at the layout and metadata format there before converting anything. Treat the
  originals as read-only and write derived data to `corpus/` or `distill/` in this repo
  (both gitignored).
- The laptop (RX 6800M) was dropped: it crashes too often. Ignore AMD/ROCm advice.
  With NVIDIA, `--amp` (bf16) and faster-whisper on CUDA both work.

## Desktop session 2026-10-12 (steps 1-3 done)
- Envs: the original ForwardTacotron run used conda `pytorch` (py3.10.11, torch 2.0.0+cu118); left
  untouched. New work uses conda `glados` (py3.11, torch 2.14.1+cu126, onnxruntime 1.31,
  faster-whisper, resemblyzer; pyworld needs `setuptools<81`). GPU persistence mode is on so the
  1600 MHz lock holds between jobs (still lost on reboot).
- export_onnx + glados_onnx work (CPU RTF ~0.24). Distill GPU smoke test passed (300 utts,
  1500 steps, --amp, adversarial stage on), but GPU utilization was only ~13% (~4.5 it/s with
  adversarial training) because the run is limited by this CPU's Python overhead. Raise the
  batch size or add CUDA graphs/torch.compile before the real distill run.
- Real data (`../ForwardTacotron/datasets/GLaDOS`, hand-transcribed by the user; treat the
  text and punctuation as ground truth): 1031 usable lines, 1.46 h (P2 856 / 1.18 h, P1 175 / 0.28 h),
  44.1 kHz mono. **823 files are raw MP3 streams with a .wav name** (scipy can't read them;
  corpus loaders now use soundfile). metadata.csv has a BOM, one row with a doubled speaker
  field, 2 rows without wavs, 21 wavs without rows (some are Curiosity core).
- `corpus/real_audit.tsv`: Whisper large-v3 WER on the real lines is ~1.3% word-weighted, and
  95% of lines are at WER <= 0.1, so the filter's `--max-wer 0.1` default is about right for
  this voice. Speaker sim to centroid: median 0.90 (P2) / 0.87 (P1); low sims are only
  sub-second clips. P1-P2 centroid sim 0.93. f0 median 156 Hz (P2) / 176 Hz (P1).
- The punctuation survives the cleaner (em dash -> `--`, `chamber-is` keeps `-`).
- Fixed `metadata.csv` in both `GLaDOS/` and `LJGLaDOS/` (backups `*.bak-2026-10-12`), with the
  user's OK: two rows had duplicate ids, so the original training paired `trainend01`/`found05`
  with the wrong text (they belonged to `mp_coop_infinifling_trainstart01` / `sp_a2_intro1_found08`);
  `escape_02_miscbabble-06` gained "Are you listening?"; added `file_deleted`; fixed the doubled
  speaker field; removed the BOM (recipes.py doesn't strip it, so line 1 used to be lost).
  Now 1032 usable GLaDOS lines. Left out: `01_part1_get_portal_gun-8` (line cut off by static
  after 3.1 s), the Curiosity core clips, and 2 rows with no audio
  (`faith_plate_intro01`, `faithplategarbage06`).

## Next steps
1. Set the 1600 MHz cap. Check `torch.cuda.is_available()` and versions; note whatever
   Python/torch environment the original ForwardTacotron run used before installing anything new.
2. `git lfs pull`, `python tools/export_onnx.py`, then a short `tools/distill` run as a GPU smoke test.
3. Inspect `../ForwardTacotron/datasets`: how many real GLaDOS lines/hours, P1 vs P2 split,
   sample rate, transcription quality. This is the fine-tuning set for the teacher and the
   `--reference` set for `tools/corpus/filter.py`. Hold some lines out for blind listening tests.
4. Teacher candidate: StyleTTS2 (explicit duration/F0/energy, phoneme input, 24 kHz,
   MIT code; check checkpoint terms). Zero-shot baseline, then fine-tune on the real
   GLaDOS lines; with 24 GB the SLM adversarial stage may fit (it is optional).
   Optional A/B: F5-TTS (text input, non-commercial weights).
5. Write a `tools/corpus/teachers.py` adapter for it (map our IPA to its espeak symbols),
   generate a few hundred sentences, run the filter, listen, compare teacher-vs-real speaker sim.
6. Then the full corpus (~60 h) -> train ForwardTacotron in `../ForwardTacotron` on
   `glados_synth` + `glados_real` speakers.
- Open idea: address-style number reading ("3392 Liliha" -> "thirty-three ninety-two").

## Step 4 in progress (2026-10-12, evening)
- The user reviewed the 105 flagged lines (`corpus/review/`); the 31 corrections and 1 exclusion
  were applied to both metadata files (backups `*.bak-2026-10-12-pre-review`). Whisper's
  punctuation (especially `!`) is NOT authoritative; the user's choices win.
- StyleTTS2 is in `../StyleTTS2` (conda env `styletts2`, cloned from `glados`). Adapter:
  `tools/corpus/styletts2_teacher.py`; `generate.py` gained `--teacher-arg k=v`.
- Hold-out: `corpus/holdout.tsv` (40 P2 lines, never trained on). References: `corpus/refs_p2|p1`.
- Zero-shot baseline: `corpus/baseline_zeroshot/index.html` (listening page from
  `tools/corpus/listen.py`, with a blind mode). Resemblyzer speaker sim can't separate real /
  current model / StyleTTS2 (all ~0.90), so it is only good for catching broken clips; pick
  teachers by ear, or find a better speaker metric.
- Fine-tune data: `tools/teacher/prep_styletts2.py` (24 kHz, espeak IPA; hand-marked hyphen
  breaks -> em dash, real compounds listed in COMPOUNDS). 927 train lines / 1.38 h.
- Fine-tuning needs `tools/teacher/train_styletts2.py`: it adds gradient checkpointing to the
  decoder, without which batch 2 runs out of memory on 24 GB. With batch 2 the SLM step needs
  `slmadv_params.batch_percentage: 1.0` (0.5 leaves 1 sample and the step silently never runs).
  The peak with everything on is ~21.6 GB.
- Running: `corpus/styletts2_ft/config.yml`, 40 epochs (diff 10, joint 20), log
  `../StyleTTS2/Models/GLaDOS/train.log`, checkpoints every 5 epochs (2.25 GB each), ~23 min/epoch.
- 2026-10-13: the 40-epoch run finished; by ear it keeps improving with more epochs (val loss is flat
  and not informative for this model). Resumed to 80 epochs with `corpus/styletts2_ft/config_resume.yml`
  (`load_only_params: false`; `train_styletts2.py` fixes upstream's off-by-one resume epoch).
  **Checkpoints now live on the HDD**: `~/hdd/machine-learning/tts/styletts2_models/GLaDOS`
  (`../StyleTTS2/Models/GLaDOS` is a symlink to it); the SSD is ~90% full. stdout:
  `corpus/styletts2_ft/train_resume.out`. Listening page per checkpoint: `corpus/finetune_eval/`.
- Checkpoint listening: `python -m tools.teacher.eval_checkpoints 44 49 ...` (styletts2 env, CPU so it can
  run beside training, ~real time) renders `corpus/holdout.tsv` -> `corpus/finetune_eval/` and the unseen
  `corpus/novel_eval.tsv` (general / directions / numbers) -> `corpus/novel_eval/`; then rebuild each page
  with `python -m tools.corpus.listen <folder> --text <tsv>`.
