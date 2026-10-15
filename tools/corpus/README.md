# Distillation corpus

Builds text corpora for distilling the GLaDOS teacher (StyleTTS2, GLaDOS fine-tune,
epoch 80) into small students: one generic `base` corpus covering all kinds of text,
with extra strength in directions, home-assistant lines and chatbot/agent replies,
plus scenario fine-tune sets (`ft_nav`, `ft_home`, `ft_agent`) for specialising the
smallest students. It also renders that text with the teacher, so each student gets
the teacher's audio and per-token durations, F0 and energy.

```
OSM extracts ──► harvest ──► names, Hawaiian lexicon, route endpoints
                    │
                    └──► Valhalla tiles ──► sampled routes ──► terse + spoken instructions
curated text, place names, numbers, prose (books / Claude-written) ─┐
                                                                    ▼
                         pool ──► frontend (normalize + Hawaiian G2P + phonemizer)
                                    ▼
                         eval set (held out) + per-profile manifests
                                    ▼
                         teacher render: wav + mel + dur/pitch/energy
```

## Setup

```bash
pip install -r tools/corpus/requirements.txt    # pyosmium, pyvalhalla, pyyaml, scipy (+ repo requirements)
git lfs pull                              # phonemizer + teacher weights
```

pyvalhalla ships the Valhalla binaries, so no Docker or system install is
needed. Building tiles for a mid-size state (Washington, Texas) takes a few
GB of RAM and some minutes. Hawaii takes seconds.

## Run it

```bash
python -m tools.corpus osm --regions hawaii                 # download, harvest, tiles, routes
python -m tools.corpus osm --regions all                    # every region in config/regions.yaml
python -m tools.corpus prose-llm --mode glados --batches 60     # Sonnet 5.5 via your Claude Code login
python -m tools.corpus prose-llm --mode home --batches 100      # also: agent, internet, nav-asides, nav-rewrite
python -m tools.corpus prose-llm --backend api              # or the Anthropic API (key or `ant auth login`)
python -m tools.corpus build --extra-dir ~/gutenberg        # eval, base, base_small, ft_nav, ft_home, ft_agent
python -m tools.corpus render --manifest corpus_work/manifests/base.jsonl \
       --shard 0/2                                          # StyleTTS2 epoch 80; run 1/2 in another process
python -m tools.corpus say "In 0.3 mi, turn L onto Kalanianaʻole Hwy" --nav
python -m pytest tools/corpus/tests
```

Everything is written under `corpus_work/` (or the path given to `--work`):

| path | contents |
|---|---|
| `osm/*.osm.pbf` | Geofabrik extracts (drop your own there to skip downloads) |
| `tiles/<state>/` | Valhalla tiles, shared by regions cut from the same state |
| `regions/<r>/names.tsv`, `refs.tsv` | every road name and ref with counts |
| `regions/<r>/hawaiian_lexicon.tsv` | Hawaiian words: marked spelling, bare spelling, variants |
| `regions/<r>/routes.jsonl` | raw Valhalla maneuvers, so text can be re-rendered without routing again |
| `prose/*.txt` | Claude-written prose (`prose-llm` appends and dedupes; a new `--seed` starts a new file) |
| `phonemes.<hash>.jsonl` | frontend cache; a new hash appears when the frontend or lexicons change |
| `manifests/{eval,base,base_small,ft_nav,ft_home,ft_agent}.jsonl` | `utt, category, text, spoken, phonemes, alpha, est_sec, ...` |
| `manifests/report.json` | hours and items per category, for the pool and for each profile |
| `render/` (shared by all manifests; each utt rendered once) | `wav/` (24 kHz), `feat/*.npz` (tokens, dur, f0, energy), `metadata.<shard>.csv` |

## Profiles

`config/profiles.yaml` sets the hours and per-category weights for each
profile. Weights are shares of audio time, not item counts.

- **base** (30 h, three speaking rates) / **base_small** (8 h): the generic mix
  every student pretrains on: GLaDOS prose, internet-style text, books, agent and
  home-assistant lines, with nav, Hawaiian names and numbers at about a quarter.
- **ft_nav**, **ft_home**, **ft_agent**: scenario fine-tune sets, `disjoint_from`
  base, for specialising a small student after pretraining.
- **eval** is drawn first and excluded from every training profile. Render it
  with every checkpoint and vocoder you want to compare.

Within each category, items are chosen greedily by new diphones, words and
street names gained per second of audio. Near-duplicate templates are capped,
so "Turn right onto X" can't fill the nav budget. If a category runs short,
the build prints a note and gives the leftover time to the other categories.
Prose, home, agent, internet and books run short until you run `prose-llm` and
add plain-text books (`--extra-dir`; Project Gutenberg works as is).

Nav text is varied on purpose: the distance can lead or trail ("In 300 ft, turn
left" / "Turn left in 300 ft" / "Coming up in 300 ft: ..."), chained maneuvers use
several joiners, turns are sometimes announced instead of ordered, and about 8% of
instructions get an in-character aside matched to the maneuver (`data/nav_asides.tsv`
plus `prose-llm --mode nav-asides`), filed as `nav_glados`. `prose-llm --mode
nav-rewrite` rewrites real instructions in character with the names kept.

## Text frontend

`tools/corpus/frontend.py` is the student's text frontend too. Its default
alphabet is espeak-ng IPA with stress marks, the teacher's own (StyleTTS2 was
fine-tuned on `phonemizer` espeak output); Hawaiian words and the place-name
overrides (`data/pronunciations_espeak.tsv`) are spliced in as espeak-style IPA,
and the teacher uses those phonemes as given. `--alphabet dp` keeps the old
DeepPhonemizer alphabet for ForwardTacotron; the plan is to retrain
deep-phonemizer on espeak-style IPA for unseen words. Keep it identical
between teacher render and student inference.

- **Normalizer** (`normalize.py`, nav mode): handles street-type suffixes
  versus titles ("Main St." is Street, "St. Charles" is Saint), compass
  letters, route refs (I-405 is "I four oh five", H-1 is "H one", FM 1960 is
  "F M nineteen sixty"), exits, distances, times, dates, ZIP codes, and
  house/grid numbers ("500 South 700 East").
- **Hawaiian G2P** (`hawaiian.py`): stress uses Pukui–Elbert feet.
  - Spellings with an ʻokina or kahakō are read strictly: a word break for
    the ʻokina, long vowels, and reduced unstressed *a*.
  - Unmarked spellings are read as Hawaiʻi English: full vowels and Hawaiian
    stress, with no glottal stops or vowel length. They still keep the
    syllable breaks of the known marked form, so "Kalanianaole" doesn't grow
    an *ao* diphthong.
  - A word counts as Hawaiian only if it is marked or appears in the Hawaii
    lexicon, so mainland names like Pewaukee and Kalamazoo stay English.
- **Symbol set**: the GLaDOS phonemizer emits no stress marks and no `ʔ`, so
  the G2P doesn't either. Stress is carried by vowel length and quality, the
  way the dictionary does it (`honolulu → hɑːnəluːluː`). Vowel choices are in
  `hawaiian.PHONES`, which you can tune by ear.
- **Overrides** (`data/pronunciations.tsv`): known place-name fixes such as
  Ojai, Puyallup, Worcester and Schuylkill, in the phonemizer's alphabet.

## Notes

- `vocoder-cpu-hq.pt` doesn't load on current PyTorch (an xnnpack op), so
  `render` defaults to `vocoder-gpu.pt`, which also runs on CPU.
- Generated route text derives from OpenStreetMap (ODbL). If you publish the
  corpus or audio, credit "© OpenStreetMap contributors".
