# GLaDOS Text-to-Speech

A small, fast GLaDOS voice for Home Assistant, the desktop, a Mac and a microcontroller.

A compact student model, distilled from a large GLaDOS-tuned teacher and fine-tuned on the real lines, speaks with
five delivery presets and a word-level melody tuned to the A440 grid like the original performance. The whole voice
is 9.6 MB, and it runs on a CPU at about 2% of real time.

> **Preliminary release.** The engine, the Wyoming server and the voice are ready to use. The per-platform packaging
> and the technical report are still in progress.
>
> Looking for the original 2023 model (`glados.py`, the Flask engine, ONNX)? It's on the
> [`v1` tag](https://github.com/R2D2FISH/glados-tts/tree/v1).

| | |
|---|---|
| **Voices** | `sarcasm` (default), `deadpan`, `announcer`, `taunt`, `rant` |
| **Speed** | about 2% of real time on one core of a 2013 Xeon; ~125 ms to first audio ([benchmarks](docs/BENCHMARKS.md)) |
| **Size** | one ~11 MB binary with the voice built in |
| **Runs on** | Linux x86-64 and arm64, macOS (Apple silicon, Neural Engine), the browser (WebAssembly), Sipeed Maix Dock (K210) |

## Home Assistant (Wyoming)

[Wyoming](https://github.com/rhasspy/wyoming) is the protocol Home Assistant uses for local speech services. The
server supports plain and streaming synthesis, so Home Assistant can start speaking an LLM's reply before the reply is
finished.

### 1. Install

**Prebuilt (Linux, x86-64 or arm64).** Static binaries with the voice built in. They run on any distribution, and on
x86-64 they pick AVX, AVX2 or AVX-512 code at start-up when the CPU has it.

```console
curl -LO https://github.com/R2D2FISH/glados-tts/releases/download/v2.0.0-preview.1/glados-wyoming-x86_64-linux   # or ...-aarch64-linux
chmod +x glados-wyoming-x86_64-linux
./glados-wyoming-x86_64-linux                # listens on tcp://0.0.0.0:10200
```

The release page lists SHA-256 sums (`SHA256SUMS`).

**Docker.** The image holds just the prebuilt binary: about 11 MB.

```console
git clone https://github.com/R2D2FISH/glados-tts && cd glados-tts
docker compose -f deploy/docker-compose.yml up -d
```

`deploy/Dockerfile.source` compiles it from source instead (`git clone --recursive`; the build stage uses the
Rust toolchain image, over 1 GB, though the final image stays small).

**From source.** Needs Rust (https://rustup.rs) and clang. The build targets the CPU it runs on.

```console
git clone --recursive https://github.com/R2D2FISH/glados-tts && cd glados-tts
./build.sh                                   # -> dist/glados-wyoming
```

**As a service.** `deploy/glados-wyoming.service` is a hardened systemd unit; the install steps are at the top of the
file.

### 2. Connect

In Home Assistant: **Settings → Devices & services → Add integration → Wyoming Protocol**. Enter the server's address
and port `10200`, then choose **glados** as the text-to-speech engine of your voice assistant and pick a voice.

### Options

```
glados-wyoming [--uri tcp://HOST:PORT | unix://PATH] [-p PRESET] [--no-melody] [--chunk N] [--pause MS] [-v]
```

| Option | |
|---|---|
| `--uri` | where to listen (default `tcp://0.0.0.0:10200`) |
| `-p`, `--preset` | the voice for requests that don't name one (default `sarcasm`) |
| `--pause` | silence between sentences, ms (default 250) |
| `--no-melody` | pitch from F0Net alone, without the word melody model |
| `-v` | log requests and timings |

## Make it faster on your machine

`./build.sh` already targets the CPU it runs on, and it's fast enough for an assistant on any recent PC. For slower
hardware, or for the fun of it, `optimize.sh` hands the tuning to a coding agent:

```console
./optimize.sh                 # builds a reference and a baseline, then starts Claude Code on optimize/PROMPT.md
./optimize.sh --agent none    # prepare only, then give optimize/PROMPT.md to any coding agent
```

The agent profiles the engine, tries build options (`--cpu`, `--pgo`, rustc flags) and writes kernel versions for your
CPU (`engine/webtts/src/kern.rs`, chosen at run time). It keeps only the changes that pass the conformance check
(`glados-bench` against the reference audio, 40 dB SNR minimum) and measurably help. Its settings and report stay in
`optimize/local/`. The same hooks work by hand: see the comment block at the top of `build.sh`.

## Other platforms

| Where | What | Docs |
|---|---|---|
| macOS, Apple silicon | a system voice (Spoken Content, VoiceOver, `say`) and a CLI; the decoder on the Neural Engine | [`engine/apple`](engine/apple/README.md) |
| Browser | the same pipeline in WebAssembly | [`engine`](engine/README.md) |
| Sipeed Maix Dock (Kendryte K210) | bare-metal Rust firmware: everything on the board, the decoder on the KPU, real time at 390 MHz | [`engine`](engine/README.md) |

All platforms read the same voice file. The Python references in `tools/k210/` are the conformance tests for each
backend. Measurements for each platform are in [docs/BENCHMARKS.md](docs/BENCHMARKS.md).

## Training and reproducing the voice

The training data isn't distributed. What ships is the tooling and the instructions to rebuild it:

1. **Corpus:** `tools/corpus/` renders a large synthetic GLaDOS corpus from a teacher model (StyleTTS2 fine-tuned on
   GLaDOS) and filters it against the real lines.
2. **Student:** `tools/student/` trains the student's parts: PhonemeNet (durations and features), F0Net, the word
   melody model, TuneGRU (A440 pitch tuning), the decoder and the spectral head.
3. **Export:** `tools/k210/tts_export.py` writes the board's files, `tools/k210/web_export.py` the native backend's,
   and `python -m tools.k210.bundle_voice pack` packs them into `voice/glados.bin`.

Training runs, caches and the corpus go under `work/` (gitignored; set `GLADOS_DATA` to put them elsewhere).
`python -m tools.fetch_models` downloads the PyTorch checkpoints the tools need from this repository's
[Releases](https://github.com/R2D2FISH/glados-tts/releases/tag/models-v1). The architecture and findings are in
`docs/` ([ARCHITECTURE-student.md](docs/ARCHITECTURE-student.md), [ABLATION-trim.md](docs/ABLATION-trim.md));
`docs/dev-notes/` holds the raw development notes.

<details>
<summary>Building a synthetic GLaDOS corpus (teacher → student)</summary>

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

</details>

## Repository layout

```
build.sh, optimize.sh   build the server and bench; optimize them for this machine with an agent
optimize/PROMPT.md      the optimizer agent's instructions
voice/glados.bin        the voice (WTB1 bundle)
engine/                 Rust: webtts (the engine), wyoming (server + bench), apple, g2p, K210 firmware (ttsrun, ...)
third_party/espeak-ng   espeak-ng 1.52.0 (submodule): the G2P's text-to-phoneme core
tools/                  Python: corpus, student training, export, references
deploy/                 Dockerfile, compose file, systemd unit
docs/                   benchmarks, architecture, ablations, specs; dev-notes/
```

## License

The repository is MIT licensed (`LICENSE`), except `third_party/espeak-ng` and `engine/g2p`, which are
GPL-3.0-or-later. The G2P compiles espeak-ng's core into every program that speaks (the server, the firmware, the web
and Apple builds), so those programs, as built and distributed, are under GPL-3.0-or-later.

The voice is modelled on Ellen McLain's performance as GLaDOS in Valve's Portal and Portal 2.
