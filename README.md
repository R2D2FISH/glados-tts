# GLaDOS Text-to-Speech

A small, fast GLaDOS voice. A compact student model, distilled from a large GLaDOS-tuned teacher and fine-tuned on the
real lines, runs end to end on a CPU in a few percent of real time. The same model and code also run on a
microcontroller board (Sipeed Maix Dock, Kendryte K210), in the browser, and on Apple silicon.

> **Preliminary release.** The engine, the Wyoming server and the voice are ready to use. Packaging, the per-platform
> builds and the technical report are still in progress.

> **Looking for the original 2023 model** (`glados.py`, the Flask engine, ONNX)? It lives on the
> [`v1` tag](https://github.com/R2D2FISH/glados-tts/tree/v1).

- **Voice:** five delivery presets: `sarcasm` (default), `deadpan`, `announcer`, `taunt` and `rant`. Each sentence's
  melody comes from a word-level melody model, tuned to the A440 grid like the original performance.
- **Speed:** about 4–6% of real time on one core of a 2013 Xeon (E5-1680 v2, AVX), and about 250–350 ms before the
  first audio.
- **Size:** the whole voice is 9.6 MB (`voice/glados.bin`). The server is one 10 MB binary with the voice compiled in.

## Run the Wyoming server (Home Assistant)

[Wyoming](https://github.com/rhasspy/wyoming) is the protocol Home Assistant uses for local speech services. The server
supports plain and streaming synthesis, so Home Assistant can start speaking an LLM's reply before the text is
complete.

```console
git clone --recursive https://github.com/R2D2FISH/glados-tts
cd glados-tts
./build.sh                    # needs Rust (https://rustup.rs) and clang
dist/glados-wyoming           # listens on tcp://0.0.0.0:10200
```

In Home Assistant, go to **Settings → Devices & services → Add integration → Wyoming Protocol**, enter this machine's
address and port `10200`, then choose **glados** as the text-to-speech engine in your voice assistant. Pick the voice
(preset) there too. Each request may name one, and requests that don't name one use the server's default.

```
glados-wyoming [--uri tcp://HOST:PORT | unix://PATH] [-p PRESET] [--no-melody] [--chunk N] [--pause MS] [-v]
```

### Docker / systemd

```console
docker compose -f deploy/docker-compose.yml up -d     # builds and starts it on port 10200
```

For a plain service, `deploy/glados-wyoming.service` is a hardened systemd unit (install steps are in the file).

### Make it faster on your machine

`./build.sh` already targets the CPU it runs on. There's more speed to find in hand-written kernels for your
instruction set, and `optimize.sh` hands that work to a coding agent:

```console
./optimize.sh                 # builds a conformance reference and a baseline, then starts Claude Code on optimize/PROMPT.md
./optimize.sh --agent none    # prepare only, then give optimize/PROMPT.md to any coding agent
```

The agent profiles the engine, tries build options (`--cpu`, `--pgo`, extra rustc flags) and kernel versions for your
CPU (`engine/webtts/src/kern.rs`, chosen at run time by feature detection), and keeps only changes that pass the
conformance check: `glados-bench` against the portable build's audio, 40 dB SNR minimum, bit-exact where possible. Its
settings and report stay in `optimize/local/`. The same hooks work by hand, as described in the comment block at the
top of `build.sh`.

## Other targets

| Where | What | Docs |
|---|---|---|
| CPU, Linux or macOS | the Wyoming server and bench (`engine/wyoming`) | this page |
| Sipeed Maix Dock (Kendryte K210) | bare-metal Rust firmware: G2P, F0Net and decoder on the KPU, real time at 390 MHz | `engine/README.md` |
| Browser | the same pipeline in WebAssembly (`engine/webtts`) | `engine/README.md` |
| Apple silicon | CLI and macOS system voice, F0Net and decoder on the Neural Engine (untested on a Mac yet) | `engine/apple/README.md` |

All targets read the same voice files, and the Python references in `tools/k210/` serve as conformance tests for each
backend.

## Training and reproducing the voice

The training data isn't distributed. What ships is the tooling and the instructions to rebuild it. The pipeline:

1. **Corpus:** `tools/corpus/` renders a large synthetic GLaDOS corpus from a teacher model (StyleTTS2 fine-tuned on
   GLaDOS) and filters it against the real lines.
2. **Student:** `tools/student/` trains the student's parts: PhonemeNet (durations and features), F0Net, the word
   melody model, TuneGRU (A440 pitch tuning), the decoder and the spectral head.
3. **Export:** `tools/k210/tts_export.py` writes the board's files, `tools/k210/web_export.py` writes the native
   backend's, and `python -m tools.k210.bundle_voice pack` packs them into `voice/glados.bin`.

Training runs, caches and the corpus go under `work/` (gitignored; set `GLADOS_DATA` to put them elsewhere).
`python -m tools.fetch_models` downloads the PyTorch checkpoints the tools need from this repository's Releases.
Architecture and findings are in `docs/` (`ARCHITECTURE-student.md`, `ABLATION-trim.md`). `docs/dev-notes/` holds
the raw development notes.

### Building a synthetic GLaDOS corpus (teacher → student)

```console
pip install -r requirements.txt -r requirements-corpus.txt
python -m tools.fetch_models
python -m tools.corpus.build_text --out work/corpus/text.tsv --hours 60 --streets my_streets.txt
python -m tools.corpus.generate --text work/corpus/text.tsv --out work/corpus/raw --teacher mymodule:MyTeacher
python -m tools.corpus.filter --raw work/corpus/raw --reference glados_real/wavs --whisper small.en --utmos
```

- **build_text:** general sentences, navigation prompts (your street names), numbers and times, phonemized with the
  repo's frontend (Hawaiian rules, `lexicon.txt`), and picked greedily to cover as many phoneme pairs as possible.
- **generate:** any teacher, through `tools/corpus/teachers.py`: a Python class with `synthesize(text, phonemes)`, or
  `--teacher command --cmd '... {text} ... {out}'`. Resumable. `--takes N` renders several versions so the filter can
  keep the best.
- **filter:** per clip, Whisper word errors, speaker similarity to the real lines, GLaDOS pitch level and spread,
  speaking rate, pauses, clipping and optional UTMOS. Results go to `scores.tsv`.

## Repository layout

```
build.sh, optimize.sh   build the host programs; optimize them for this machine with an agent
optimize/PROMPT.md      the optimizer agent's instructions
voice/glados.bin        the voice (WTB1 bundle of the card files)
engine/                 Rust: webtts (the engine), wyoming (server + bench), apple, g2p, K210 firmware (ttsrun, ...)
third_party/espeak-ng   espeak-ng 1.52.0 (submodule): the G2P's text-to-phoneme core
tools/                  Python: corpus, student training, export, references
deploy/                 Dockerfile, compose file, systemd unit
docs/                   architecture, ablations, specs; dev-notes/
```

## License

The repository is MIT licensed (`LICENSE`), except `third_party/espeak-ng` and `engine/g2p`, which are GPL-3.0-or-later.
The G2P compiles espeak-ng's core into every program that speaks (the server, the firmware, the web and Apple
builds), so those programs, as built and distributed, are under GPL-3.0-or-later.

The voice is modelled on Ellen McLain's performance as GLaDOS in Valve's Portal and Portal 2.
