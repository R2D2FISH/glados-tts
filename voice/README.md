# The voice

`glados.bin` is the GLaDOS voice in one file: a WTB1 bundle of the card files the engines read.

| file | what |
|---|---|
| G2P.BIN | the device G2P's data (espeak-ng's English rules and dictionary, the normalizer's tables) |
| PHONW.BIN | PhonemeNet: durations and phoneme features per preset |
| WF0P*.BIN, WF0L*.BIN | F0Net per preset, plain and melody-conditioned (f16 weights) |
| MELO.BIN | the word melody model |
| TUNEG.BIN | TuneGRU, the A440 pitch tuner |
| WDEC.BIN, DECQ.BIN | the decoder (f16 weights) and its input quantization |
| HEAD8.BIN | the spectral head (int8, low rank), before the iSTFT |

Presets (F0Net clusters): sarcasm 0, deadpan 1, announcer 2, taunt 4, rant 5.

Rebuild it from the student's checkpoints with `tools/k210/tts_export.py` (the board's files) and
`tools/k210/web_export.py` (the native backend's), then `python -m tools.k210.bundle_voice pack CARD_DIR glados.bin`.
`python -m tools.k210.bundle_voice list glados.bin` shows what's inside.
