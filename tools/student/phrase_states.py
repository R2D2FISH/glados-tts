"""Phrase-level delivery states (2026-11-10 oracle test): does the melody model gain from WHERE in the line the delivery
changes, over a single line-level state built the same way?

Phrases: runs of words split at punctuation (tokens 1..15) or at a space held >= PAUSE frames. Each phrase is described
by register (median F0 vs the preset median, cents), range (p90 - p10, cents), slope (cents/s), speaking rate
(tokens/s) and loudness vs the line mean. K-means on the corpus train phrases (standardized) gives K states; the
line-level control describes the whole line the same way and clusters it with the same K. Both are derived from the
teacher's own pitch, so both leak some of the target; the gap between them is the value of the time structure.

writes <out>_phrase_k<K>.pkl and <out>_line_k<K>.pkl: {'k', 'mode', 'seg': {utt: int8 [S] state per segment}}

    python -m tools.student.phrase_states --distill --distill-manifest distill_books_all --k 8 16 \
        --out work/student/phrase_states/states
"""
import argparse
import pickle
import time
from pathlib import Path

import numpy as np
from sklearn.cluster import KMeans

from tools.student.data import load_split
from tools.student.model import SPACE_TOKEN
from tools.student.notes import C2
from tools.student.prosody_codes import segments

PAUSE = 12            # frames of 256 samples at 24 kHz: 128 ms
FPS = 24000 / 256
MIN_VOICED = 6


def phrases(it):
    """-> segs, phrase index per segment (a boundary separator belongs to the phrase before it)"""
    segs = segments(it.tokens)
    idx, p, seen_word = np.zeros(len(segs), np.int32), 0, False
    for k, (a, b, word) in enumerate(segs):
        idx[k] = p
        if word:
            seen_word = True
        elif seen_word and (it.tokens[a] < SPACE_TOKEN or it.frames[a] >= PAUSE):
            p += 1; seen_word = False
    if not seen_word and p > 0:       # trailing separators: fold into the last phrase
        idx[idx == p] = p - 1
    return segs, idx


def describe(it, frames_mask, pm):
    v = (it.voiced > 0) & frames_mask
    if v.sum() < MIN_VOICED:
        return None
    lf = it.log_f0[v]; t = np.flatnonzero(v) / FPS
    c = (lf - pm) * C2
    slope = np.polyfit(t, c, 1)[0] if t[-1] > t[0] else 0.0
    span = frames_mask.sum() / FPS
    return [np.median(c), np.percentile(c, 90) - np.percentile(c, 10), np.clip(slope, -3000, 3000),
            0.0 if span <= 0 else 1.0 / span, float(it.energy[frames_mask].mean() - it.energy.mean())]


def line_and_phrase_desc(it, pm):
    segs, idx = phrases(it)
    edges = np.r_[0, np.cumsum(it.frames)]
    n = len(it.voiced)
    words = np.zeros(n, bool); per = {}
    for k, (a, b, word) in enumerate(segs):
        if word:
            words[edges[a]:edges[b]] = True
            per.setdefault(idx[k], np.zeros(n, bool))[edges[a]:edges[b]] = True
    ntok = {}
    for k, (a, b, word) in enumerate(segs):
        if word: ntok[idx[k]] = ntok.get(idx[k], 0) + (b - a)
    line = describe(it, words, pm)
    if line is None:
        return None
    line[3] = sum(ntok.values()) * line[3]
    pd = {}
    for p, mk in per.items():
        d = describe(it, mk, pm)
        if d is not None:
            d[3] = ntok[p] * d[3]
        pd[p] = d if d is not None else list(line)        # too little voicing: the line's own values
    return segs, idx, line, pd


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--k', type=int, nargs='+', default=[8, 16])
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--distill', action='store_true')
    ap.add_argument('--distill-manifest', default='distill_books_all')
    args = ap.parse_args()
    w = Path(args.work); t0 = time.time()
    train = load_split(w / 'render', [w / 'manifests/presets_train.jsonl'], None, 24000, 256)
    val = load_split(w / 'render', [w / 'manifests/presets_eval.jsonl'], None, 24000, 256)
    extra = load_split(w / 'render_distill', [w / 'manifests' / f'{args.distill_manifest}.jsonl'], None, 24000, 256) if args.distill else []
    pre = lambda u: int(u.rsplit('_p', 1)[1])
    pm = {p: float(np.median(np.concatenate([it.log_f0[it.voiced > 0] for it in train if pre(it.utt) == p]))) for p in range(5)}
    print(f'{len(train)} train, {len(val)} val, {len(extra)} distill lines, {time.time() - t0:.0f} s', flush=True)
    D = {}
    for it in train + val + extra:
        r = line_and_phrase_desc(it, pm[pre(it.utt)])
        if r is not None:
            D[it.utt] = r
    tr = [it.utt for it in train if it.utt in D]
    P = np.array([d for u in tr for d in D[u][3].values()], float); L = np.array([D[u][2] for u in tr], float)
    nph = np.array([len(D[u][3]) for u in D])
    print(f'{len(D)} lines described; phrases per line mean {nph.mean():.2f}, median {np.median(nph):.0f}, '
          f'one-phrase lines {np.mean(nph == 1):.0%}; {time.time() - t0:.0f} s', flush=True)
    mu, sd = P.mean(0), P.std(0) + 1e-9
    for K in args.k:
        for mode in ('phrase', 'line'):
            X = (P - mu) / sd if mode == 'phrase' else (L - mu) / sd
            km = KMeans(K, n_init=8, random_state=0).fit(X)
            seg = {}
            for u, (segs, idx, line, pd) in D.items():
                if mode == 'phrase':
                    lab = km.predict((np.array([pd[p] for p in sorted(pd)]) - mu) / sd)
                    m = dict(zip(sorted(pd), lab))
                    seg[u] = np.array([m.get(i, m[max(m)]) for i in idx], np.int8)
                else:
                    seg[u] = np.full(len(segs), km.predict(((np.array(line) - mu) / sd)[None])[0], np.int8)
            sizes = np.bincount(km.labels_, minlength=K)
            print(f'K={K} {mode}: cluster sizes min/median/max {sizes.min()}/{int(np.median(sizes))}/{sizes.max()}; '
                  f'centres (register, range, slope, rate, loudness) {np.round(km.cluster_centers_ * sd + mu, 1).tolist()}', flush=True)
            if mode == 'phrase':
                multi = [s for u, s in seg.items() if len(D[u][3]) > 1]
                print(f'   lines whose phrase state changes at least once: {np.mean([len(set(s.tolist())) > 1 for s in multi]):.0%} of multi-phrase lines', flush=True)
            path = Path(f'{Path(args.out).expanduser()}_{mode}_k{K}.pkl'); path.parent.mkdir(parents=True, exist_ok=True)
            pickle.dump({'k': K, 'mode': mode, 'seg': seg, 'mu': mu, 'sd': sd, 'centres': km.cluster_centers_}, open(path, 'wb'))
            print(f'   -> {path}', flush=True)


if __name__ == '__main__':
    main()
