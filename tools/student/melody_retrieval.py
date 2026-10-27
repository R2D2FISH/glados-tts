"""Nearest-neighbour melody retrieval: deliberate by construction. For a new line, find the most similar training line
of the same preset (cosine on the mean of its words' text features, with a word-count penalty) and copy that line's
word-level melody (50-cent level codes), word by word at the same relative position. Every melody is a real teacher
pattern, never an average. A baseline for the learned melody models; on the device it is a table of templates.

    python -m tools.student.melody_retrieval --codes ~/hdd/machine-learning/tts/student/codes_level50.pkl
"""
import argparse
import json
import pickle
from pathlib import Path

import numpy as np
import torch

from tools.student.eval_prosody_lm import pattern, word_cents
from tools.paths import DATA


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--codes', required=True)
    ap.add_argument('--cache', default=str(DATA / 'student/cache/shape_words.pkl'),
                    help='per-word text features (shape_codes.py cache)')
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--count-w', type=float, default=0.5, help='penalty per relative word-count difference')
    ap.add_argument('--k', type=int, default=1, help='>1: median of the top-k melodies (hedges; for comparison)')
    args = ap.parse_args()
    cb = pickle.load(open(Path(args.codes).expanduser(), 'rb'))
    b, R = cb['bin'], cb['range']
    utts, rows, S, X = pickle.load(open(Path(args.cache).expanduser(), 'rb'))
    U = np.array([u for u, _ in rows])
    emb = np.zeros((len(utts), X.shape[1])); cnt = np.bincount(U, minlength=len(utts))
    np.add.at(emb, U, X); ok = cnt > 0; emb[ok] /= cnt[ok, None]
    emb = emb - emb[ok].mean(0); emb /= np.linalg.norm(emb, axis=1, keepdims=True).clip(1e-6)
    val_texts = {json.loads(l)['utt'][:12] for l in open(Path(args.work) / 'manifests/presets_eval.jsonl')}
    pre = np.array([int(u.rsplit('_p', 1)[1]) for u in utts])
    lv = [word_cents(cb['token_codes'][u], b, R) if u in cb['token_codes'] else np.zeros(0) for u in utts]
    nw = np.array([len(x) for x in lv])
    is_val = np.array([u[:12] in val_texts for u in utts]) & ok
    is_tr = ~is_val & ok & np.array(['_a100_' in u for u in utts])     # one render per training text
    sp, corr, dirs, oerr, err = [], [], [], [], []
    for i in np.flatnonzero(is_val):
        cand = np.flatnonzero(is_tr & (pre == pre[i]) & (nw >= 2))
        score = emb[cand] @ emb[i] - args.count_w * np.abs(nw[cand] - nw[i]) / max(nw[i], 1)
        top = cand[np.argsort(-score)[:args.k]]
        n = nw[i]
        picks = []
        for j in top:
            src = lv[j]
            vi = np.flatnonzero(~np.isnan(src))
            if len(vi) == 0:
                continue
            pos = np.round(np.linspace(0, len(src) - 1, n)).astype(int)        # same relative position, real notes
            pos = np.array([vi[np.argmin(np.abs(vi - p))] for p in pos])      # nearest voiced word
            picks.append(src[pos])
        if not picks:
            continue
        q = np.median(np.stack(picks), 0)
        q = np.round((q + R) / b) * b - R                                      # back onto the 50-cent bins
        t = lv[i]
        m = ~np.isnan(t)
        if m.sum() < 3:
            continue
        tt, qq = torch.tensor(t[m]), torch.tensor(q[m])
        err.append((qq - tt).abs()); pattern(tt, qq, sp, corr, dirs, oerr)
    err = torch.cat(err)
    print(f'retrieval k={args.k} count_w={args.count_w}: word level |err| mean {err.mean():.0f} c | pattern: corr {np.nanmean(corr):.2f}, '
          f'move direction {np.mean(dirs):.2f}, offset-removed err {np.mean(oerr):.0f} c, move spread {np.mean(sp):.2f} '
          f'({len(corr)} lines)', flush=True)


if __name__ == '__main__':
    main()
