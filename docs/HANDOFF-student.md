# Handoff: distillation corpus + compact student (2026-10-15, evening)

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
  `_p{preset}` suffix), split into `presets_train.jsonl` / `presets_eval.jsonl` (476 eval rows). Rendered
  16:33, no errors. Filter was running at 17:10 (3 shards, ~75 min left), chained to the merge + rescore,
  which writes `corpus_work/render_presets/keep.txt`. If that file is missing, re-run the merge (concat
  `render_presets/scores.{0,1,2}.tsv` into `scores.tsv`, stripping `../render/` from `file`) and
  `python -m tools.corpus.rescore --raw corpus_work/render_presets`.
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
- **Next step (not started):** stage 1 on the preset corpus, conditioned on the preset centre:

      python -m tools.student.train_predictors --out ~/hdd/machine-learning/tts/student/stage1_presets \
          --style --preset-centroids ~/hdd/machine-learning/tts/style_clusters/clustering.npz \
          --train presets_train --val presets_eval --keep corpus_work/render_presets/keep.txt --epochs 25

  Note: `--keep` adds to `render/keep.txt` internally (keep_all.txt); the presets' utt names only appear in
  `render_presets/keep.txt`, so that file must exist. Expect held-out error clearly below the old floor;
  report it to the user. Then stage 2 (decoder on teacher features, GAN + spectral losses, float head and
  iSTFT in the graph), stage 3 joint, stage 4 QAT (accelerator nets only), per SPEC.md.
- Listening preview trick: `StyleTTS2Teacher.synthesize(..., override={'dur', 'f0', 'energy'})` voices a
  student's prosody with the teacher's decoder (how the user heard "v1").

## Open items for the user
- Push the branch. Provide the K210 (and ideally a Pi 5) for on-board tests.
- Pending ideas: more filter shards (CPU-bound), simple-category speaker check on short clips, deep-
  phonemizer 1-3M Pi version, P1 coverage is via the announcer preset (cluster 2 is the Portal 1 cluster).
