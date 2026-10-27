"""Discrete per-word pitch contour types (docs/HANDOFF-student.md, session 4).

The student hedges: where the teacher might rise or fall on a word it does a bit of both (moves 0.65 of the teacher's
size; the teacher itself varies ~47 cents per move between renders of the same line). Plan: describe each word's
teacher contour, cluster the descriptors into a small codebook, condition F0Net on the code (it draws the chosen
contour) and predict the codes with a tiny autoregressive model (prosody_lm.py) that commits to one per word.

Segments: a word is a run of tokens between separators (1..SPACE_TOKEN: punctuation and space); each separator
token is its own segment with code BREAK. Descriptor: the word's teacher log-F0 (unvoiced interpolated,
notes.fuzzy_kf), in cents relative to the utterance's voiced median, sampled at NPTS points over 10-90% of its voiced
span (the teacher's pitch at voicing edges is unreliable: endpoint spread was ~2x the inner points'). Words with < MIN_VOICED voiced frames get code UNVOICED. Codes: BREAK=0, UNVOICED=1, clusters 2...

    python -m tools.student.prosody_codes --out ~/hdd/machine-learning/tts/student/codes_k64.npz --k 64

--mode level (the user's factorisation, 2026-10-22): the code is the word's absolute base level only, the median
of its inner voiced log-F0 in cents relative to its preset's median over the training set, in --bin cent bins
clipped to +-RANGE; the sentence melody is a sequence of discrete word notes picked by prosody_lm, and F0Net draws
the shape inside the word around it. Codes: BREAK, UNVOICED, then bins low to high.

--mode settle_peak (the user's grace notes, 2026-10-23; tools/student/ornaments.py): two notes per word. Level = the
note the word settles on (median of the second half of its voiced frames, edge frames dropped), same bins as level
mode; peak = how far above it the word's early peak (max over the first 60%) sits, in PEAK_BIN cent bins 0..N_PEAK-1
(0 = no upper note). On the teacher 39% of phrase-final words start >= 400 c above where they settle; the level-coded
F0Net drew 12% given the teacher's levels: the median level can't say there are two notes. Written as a level_shape
codebook (token_shapes = peak bin, -1 on separators and unvoiced words), so train_swapd and eval_f0_words read it.
"""
import argparse
import pickle
import time
from pathlib import Path

import numpy as np

from tools.student.data import load_split
from tools.student.model import SPACE_TOKEN
from tools.student.notes import C2, fuzzy_kf, interp_np
from tools.paths import DATA

NPTS, MIN_VOICED = 8, 3
PEAK_BIN, N_PEAK = 150.0, 6
SNAP_FRAMES = 6        # --snap: a peak that falls to within 20% of its height above the settle level in <= this many frames (64 ms)
RANGE = 1200.0
BREAK, UNVOICED, FIRST = 0, 1, 2


def segments(tokens):
    """-> [(tok_start, tok_end, is_word)] covering all tokens"""
    out, i, n = [], 0, len(tokens)
    while i < n:
        if 1 <= tokens[i] <= SPACE_TOKEN:
            out.append((i, i + 1, False)); i += 1
            continue
        j = i
        while j < n and not (1 <= tokens[j] <= SPACE_TOKEN):
            j += 1
        out.append((i, j, True)); i = j
    return out


def descriptors(it):
    """-> segs, desc [S, NPTS] (nan rows for breaks / unvoiced words)"""
    segs = segments(it.tokens)
    v = it.voiced > 0
    lf = fuzzy_kf(interp_np(it.log_f0, it.voiced))
    c = (lf - (np.median(lf[v]) if v.any() else 0)) * C2
    edges = np.r_[0, np.cumsum(it.frames)]
    desc = np.full((len(segs), NPTS), np.nan, np.float32)
    for k, (a, b, word) in enumerate(segs):
        if not word:
            continue
        s, e = edges[a], edges[b]
        vi = np.flatnonzero(v[s:e])
        if len(vi) < MIN_VOICED:
            continue
        lo, hi = vi[0] + 0.1 * (vi[-1] - vi[0]), vi[-1] - 0.1 * (vi[-1] - vi[0])   # pitch at voicing edges is unreliable
        desc[k] = np.interp(np.linspace(lo, hi, NPTS), np.arange(e - s), c[s:e])
    return segs, desc


def word_levels(it, preset_median):
    """-> segs, level [S] in cents vs the preset median (nan for separators / unvoiced words)"""
    segs = segments(it.tokens)
    v = it.voiced > 0
    edges = np.r_[0, np.cumsum(it.frames)]
    lv = np.full(len(segs), np.nan, np.float32)
    for k, (a, b, word) in enumerate(segs):
        if not word:
            continue
        s, e = edges[a], edges[b]
        vi = np.flatnonzero(v[s:e])
        if len(vi) < MIN_VOICED:
            continue
        lo, hi = vi[0] + int(0.1 * (vi[-1] - vi[0])), vi[-1] - int(0.1 * (vi[-1] - vi[0]))
        x = it.log_f0[s:e][lo:hi + 1][v[s:e][lo:hi + 1]]
        lv[k] = (np.median(x) - preset_median) * C2
    return segs, lv


def settle_peaks(it, preset_median, snap=False):
    """-> segs, settle level [S] (cents vs the preset median, nan for separators / unvoiced words), peak bin [S] (-1 there)"""
    segs = segments(it.tokens)
    v = it.voiced > 0
    edges = np.r_[0, np.cumsum(it.frames)]
    lv = np.full(len(segs), np.nan, np.float32)
    pk = np.full(len(segs), -1, np.int64)
    for k, (a, b, word) in enumerate(segs):
        if not word:
            continue
        s, e = edges[a], edges[b]
        x = it.log_f0[s:e][v[s:e]]
        if len(x) < MIN_VOICED:
            continue
        if len(x) >= 6:
            x = x[1:-1]                      # pitch at voicing edges is unreliable
        n = len(x)
        settle = np.median(x[n // 2:])
        lv[k] = (settle - preset_median) * C2
        head = x[:max(1, int(0.6 * n))]
        up = (head.max() - settle) * C2
        pk[k] = int(np.clip(np.floor(up / PEAK_BIN), 0, N_PEAK - 1))
        if snap and pk[k] > 0:         # classes N_PEAK.. 2 N_PEAK-2: the same peak bins 1.., falling fast (a snap, "Good news")
            pi = int(np.argmax(head))
            below = np.flatnonzero((x[pi:] - settle) * C2 < 0.2 * up)
            if len(below) and below[0] <= SNAP_FRAMES:
                pk[k] += N_PEAK - 1
    return segs, lv, pk


def preset_of(utt):
    return int(utt.rsplit('_p', 1)[1])


def level_bins(lv, bin_c):
    n = int(2 * RANGE / bin_c) + 1
    codes = np.full(len(lv), UNVOICED, np.int64)
    ok = ~np.isnan(lv)
    codes[ok] = FIRST + np.clip(np.round((lv[ok] + RANGE) / bin_c), 0, n - 1).astype(np.int64)
    return codes, n


def assign(desc, centroids):
    codes = np.full(len(desc), UNVOICED, np.int64)
    ok = ~np.isnan(desc[:, 0])
    if ok.any():
        d = ((desc[ok, None, :] - centroids[None]) ** 2).sum(-1)
        codes[ok] = FIRST + d.argmin(1)
    return codes


def token_codes(segs, codes, n_tokens):
    out = np.zeros(n_tokens, np.int64)
    for (a, b, word), c in zip(segs, codes):
        out[a:b] = c if word else BREAK
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--k', type=int, default=64)
    ap.add_argument('--mode', choices=['shape', 'level', 'settle_peak'], default='shape')
    ap.add_argument('--snap', action='store_true', help='settle_peak: split each peak bin into slow / fast fall (SNAP_FRAMES)')
    ap.add_argument('--bin', type=float, default=50.0, help='level mode: bin width in cents')
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--keep', default=str(DATA / 'student/stage1_presets_pos/keep_all.txt'))
    ap.add_argument('--distill-manifest', default='distill_books', help='manifest name for --distill')
    ap.add_argument('--distill', action='store_true', help='level mode: also code the prosody-only distillation lines '
                    '(render_distill, manifests/distill_books.jsonl; no keep filter, they have no audio to score) with '
                    "the training set's preset medians")
    args = ap.parse_args()
    from sklearn.cluster import MiniBatchKMeans
    w = Path(args.work)
    keep = Path(args.keep).expanduser()
    t0 = time.time()
    train = load_split(w / 'render', [w / 'manifests/presets_train.jsonl'], keep, 24000, 256)
    val = load_split(w / 'render', [w / 'manifests/presets_eval.jsonl'], keep, 24000, 256)
    print(f'{len(train)} train / {len(val)} val, {time.time() - t0:.0f} s', flush=True)
    if args.mode in ('level', 'settle_peak'):
        pm = {}
        for p_ in sorted({preset_of(it.utt) for it in train}):
            pm[p_] = float(np.median(np.concatenate([it.log_f0[it.voiced > 0] for it in train if preset_of(it.utt) == p_])))
        print('preset median Hz', {k: round(float(np.exp(v)), 1) for k, v in pm.items()}, flush=True)
        extra = load_split(w / 'render_distill', [w / 'manifests' / f'{args.distill_manifest}.jsonl'], None, 24000, 256) if args.distill else []
        if extra:
            print(f'{len(extra)} distillation lines', flush=True)
        codes, lvs, peaks, pks = {}, [], {}, []
        for it in train + val + extra:
            if args.mode == 'settle_peak':
                segs, lv, pk = settle_peaks(it, pm[preset_of(it.utt)], args.snap)
                tp = np.full(len(it.tokens), -1, np.int64)
                for (a, b, _), q in zip(segs, pk):
                    tp[a:b] = q
                peaks[it.utt] = tp
                pks.append(pk[pk >= 0])
            else:
                segs, lv = word_levels(it, pm[preset_of(it.utt)])
            c, n = level_bins(lv, args.bin)
            codes[it.utt] = token_codes(segs, c, len(it.tokens))
            lvs.append(lv[~np.isnan(lv)])
        allv = np.concatenate(lvs)
        print(f'{len(allv)} voiced words: level quantiles (c) {np.quantile(allv, [.01, .1, .5, .9, .99]).round(0)}; '
              f'clipped {np.mean(np.abs(allv) > RANGE):.4f}; {n} bins of {args.bin:.0f} c', flush=True)
        out = Path(args.out).expanduser()
        if args.mode == 'settle_peak':
            n_pk = 2 * N_PEAK - 1 if args.snap else N_PEAK
            print('peak bins (x %.0f c%s):' % (PEAK_BIN, '; then the same bins 1.. falling fast' if args.snap else ''),
                  (np.bincount(np.concatenate(pks), minlength=n_pk) / sum(map(len, pks))).round(4), flush=True)
            with open(out.with_suffix('.pkl'), 'wb') as f:
                pickle.dump({'mode': 'level_shape', 'peak_mode': True, 'peak_bin': PEAK_BIN, 'n_shapes': n_pk, 'snap': args.snap, 'token_shapes': peaks,
                             'k': n, 'bin': args.bin, 'range': RANGE, 'preset_median': pm, 'token_codes': codes}, f)
            print('->', out.with_suffix('.pkl'))
            return
        with open(out.with_suffix('.pkl'), 'wb') as f:
            pickle.dump({'mode': 'level', 'k': n, 'bin': args.bin, 'range': RANGE, 'preset_median': pm, 'token_codes': codes}, f)
        print('->', out.with_suffix('.pkl'))
        return
    D = {}
    for i, it in enumerate(train + val):
        D[it.utt] = descriptors(it)
        if i % 5000 == 0:
            print(f'descriptors {i}', flush=True)
    tr = np.concatenate([D[it.utt][1] for it in train])
    tr = tr[~np.isnan(tr[:, 0])]
    print(f'{len(tr)} voiced train words; descriptor std per point {tr.std(0).round(0)} c', flush=True)
    km = MiniBatchKMeans(args.k, batch_size=4096, n_init=5, random_state=0).fit(tr)
    cent = km.cluster_centers_.astype(np.float32)
    codes = {u: token_codes(segs, assign(d, cent), len(segs) and segs[-1][1]) for u, (segs, d) in D.items()}
    va = np.concatenate([D[it.utt][1] for it in val]); va = va[~np.isnan(va[:, 0])]
    rec = np.sqrt(((va - cent[assign(va, cent) - FIRST]) ** 2).mean())
    use = np.bincount(np.concatenate([assign(d[~np.isnan(d[:, 0])], cent) for d in (D[it.utt][1] for it in train)]), minlength=FIRST + args.k)
    print(f'val descriptor rms {np.sqrt((va ** 2).mean()):.0f} c -> quantisation error {rec:.0f} c; '
          f'code use min/median/max {use[FIRST:].min()}/{int(np.median(use[FIRST:]))}/{use[FIRST:].max()}', flush=True)
    out = Path(args.out).expanduser()
    np.savez(out, centroids=cent)
    with open(out.with_suffix('.pkl'), 'wb') as f:
        pickle.dump({'k': args.k, 'npts': NPTS, 'token_codes': codes}, f)
    print('->', out, out.with_suffix('.pkl'))


if __name__ == '__main__':
    main()
