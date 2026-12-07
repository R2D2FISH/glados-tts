"""Board captures /TTS/Snnn.RAW vs host renders of the same streamed pieces: where does the board's audio depart?
    python -m tools.k210.cap_compare CAP_DIR BOOK.TXT N   (CAP_DIR: Snnn.RAW pulled from /TTS after a ttsrun capture,
    /TTS/CAPTURE.TXT = N; BOOK.TXT: the one on the card). A healthy piece has median dist ~0.55; a corrupted one >1.2
"""
import sys
from pathlib import Path

import numpy as np
import scipy.signal as ss
import torch

from tools.chat.tts import StudentVoice
from tools.k210.g2p_check import Core

cap, book, n = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
core = Core()
v = StudentVoice(preset='announcer')
pieces, lines, k = [], [l.strip() for l in book.read_text(encoding='utf-8').splitlines()], 0
while k < len(lines) and len(pieces) < n:
    line = lines[k]
    k += 1
    if not line or line.startswith('#'):
        continue
    # ttsrun's read_sentence: a short sentence goes with the next one of its paragraph (FUSE_BELOW, FUSE_MAX)
    while len(line.encode()) < 40 and k < len(lines) and lines[k] and not lines[k].startswith('#') and len(line.encode()) + 1 + len(lines[k].encode()) <= 130:
        line += ' ' + lines[k]
        k += 1
    pieces += core.lines(line, 140)


def logspec(y):
    _, _, z = ss.stft(y, 24000, nperseg=1024, noverlap=1024 - 600)  # 25 ms hops
    return np.log10(np.abs(z) ** 2 + 1e-8)


for i in range(n):
    f = cap / f'S{i:03d}.RAW'
    if not f.exists():
        break
    d = np.frombuffer(f.read_bytes(), '<i2').astype(np.float32) / 32767
    text, tok = pieces[i]
    with torch.no_grad():
        h, _ = v.fs.full_student(v.phon, v.f0net, v.sproj, v.dec, v.head, np.asarray(tok, np.int64), v.style, 24000, 256,
                                 v.dev, cents=v.cents, melody=v.melody)
    a, b = logspec(d), logspec(h)
    energy = b.max(0) > -4                  # frames where the host has signal
    if len(d) != len(h):                    # board durations drift a few hops from the host's, the same way every run
        near = [np.abs(a[:, max(0, k - 12):k + 13] - b[:, [k]]).mean(0).min() for k in range(b.shape[1])]
        print(f'{i:3d} {len(d) / 24000:5.2f} s  median dist {np.median(np.array(near)[energy]):.2f} (aligned, {(len(d) - len(h)) / 256:+.0f} hops)  {text[:50]}')
        continue
    dist = np.abs(a - b).mean(0)            # per 25 ms frame, mean |log power| difference
    bad = np.where((dist > 1.5) & energy)[0]
    runs = []
    for k in bad:
        if runs and k - runs[-1][1] <= 2:
            runs[-1][1] = k
        else:
            runs.append([k, k])
    runs = [(s * 0.025, e * 0.025) for s, e in runs if e - s >= 3]
    print(f'{i:3d} {len(d) / 24000:5.2f} s  median dist {np.median(dist[energy]):.2f}  peak {np.abs(d).max():.2f}/{np.abs(h).max():.2f}'
          f'  {"BAD " + ", ".join(f"{s:.2f}-{e:.2f}s" for s, e in runs) if runs else ""}  {text[:50]}')
