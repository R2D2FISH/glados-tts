"""Grow a per-word pitch SHAPE vocabulary on top of the 50-cent word levels by statistically guided mutation
(the user's idea, 2026-10-22: start from the baseline tokens and mutate them).

Code per word = (level bin, shape id); shapes are shared across levels. Start: one shape. Each round, for every shape
with enough words:
  candidate  -- two-bump test on its words' shapes (BIC of a 1- vs 2-component Gaussian mixture along the split axis)
  direction  -- the first canonical-correlation direction between shape (DCT coefficients 1..NC of the word's
                level-removed contour) and the word's text features: the most text-predictable shape variation
  split      -- 2-means along that direction
  accept iff -- (a) test-retest: the teacher's renders of the same line at 0.9x/1.0x/1.1x put the word on the same
                side (Cohen's kappa >= --kappa), so it is the teacher's choice, not render noise; and
                (b) predictability: a logistic probe from text features to the side beats the prior on held-out
                lines by >= --gain nats/word (the melody model has to predict it from text)
The accepted split with the largest reconstruction gain is applied; repeat until none qualifies. Then a few rounds of
text-prior reassignment: each word goes to the shape minimising squared shape distance - lam * log p_probe(shape|text).

    python -m tools.student.shape_codes --levels ~/hdd/machine-learning/tts/student/codes_level50.pkl \
        --out ~/hdd/machine-learning/tts/student/codes_level50_shape.pkl
"""
import argparse
import os
import pickle
import time
from multiprocessing import Pool
from pathlib import Path

import numpy as np
from scipy.fft import dct

from tools.student.data import load_split
from tools.student.prosody_codes import descriptors

NC = 4            # DCT coefficients 1..NC (slope, curvature, ...); DC (level) is the level code's job


def _desc(it):
    segs, d = descriptors(it)
    return it.utt, segs, d


def word_table(items, workers):
    """-> utt list, per word: (utt index, segment index, shape [NC]) for voiced words"""
    with Pool(workers) as p:
        res = p.map(_desc, items, chunksize=64)
    rows, shapes = [], []
    for ui, (u, segs, d) in enumerate(res):
        for k, row in enumerate(d):
            if np.isnan(row[0]):
                continue
            c = dct(row - row.mean(), norm='ortho')[1:NC + 1]
            rows.append((ui, k)); shapes.append(c)
    return [r[0] for r in res], np.array(rows), np.array(shapes, np.float32)


def text_features(items, stage1, device):
    import torch
    from tools.student.k210_f0net import load as load_stage1
    from tools.student.prosody_lm import segment_features
    _, phon, _, sproj = load_stage1(stage1)
    with torch.no_grad():
        F_ = segment_features(items, phon.to(device).eval(), sproj.to(device).eval(), torch.device(device))
    return {u: f for u, (f, _) in F_.items()}


def cca_dir(S, X, reg=1e-2):
    """first canonical direction in shape space between S [n, NC] and X [n, p]"""
    S = S - S.mean(0); X = X - X.mean(0)
    Css = S.T @ S / len(S) + reg * np.eye(S.shape[1])
    Cxx = X.T @ X / len(X) + reg * np.eye(X.shape[1])
    Csx = S.T @ X / len(S)
    Ls = np.linalg.cholesky(np.linalg.inv(Css))
    M = Ls.T @ Csx @ np.linalg.solve(Cxx, Csx.T) @ Ls
    w, V = np.linalg.eigh(M)
    return Ls @ V[:, -1], float(np.sqrt(max(w[-1], 0)))


def bic_two_bumps(z):
    from sklearn.mixture import GaussianMixture
    z = z[:, None]
    b1 = GaussianMixture(1).fit(z).bic(z)
    b2 = GaussianMixture(2, n_init=2, random_state=0).fit(z).bic(z)
    return (b1 - b2) / len(z)            # > 0: two components fit better (per word)


def kappa(a, b):
    po = np.mean(a == b)
    pa, pb = a.mean(), b.mean()
    pe = pa * pb + (1 - pa) * (1 - pb)
    return (po - pe) / max(1 - pe, 1e-9)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--levels', required=True, help='prosody_codes --mode level .pkl (the base tokens)')
    ap.add_argument('--out', required=True)
    ap.add_argument('--stage1', default='~/hdd/machine-learning/tts/student/stage1_presets_pos/best.pt')
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--cache', default='~/hdd/machine-learning/tts/student/cache/shape_words.pkl')
    ap.add_argument('--min-words', type=int, default=4000)
    ap.add_argument('--kappa', type=float, default=0.4)
    ap.add_argument('--gain', type=float, default=0.03, help='held-out probe gain over the prior, nats/word')
    ap.add_argument('--max-shapes', type=int, default=16)
    ap.add_argument('--lam', type=float, default=0.05, help='reassignment: weight of -log p(shape|text) vs shape distance')
    ap.add_argument('--workers', type=int, default=8)
    ap.add_argument('--device', default='cpu')
    args = ap.parse_args()
    from sklearn.decomposition import PCA
    from sklearn.linear_model import LogisticRegression
    cache = Path(args.cache).expanduser()
    w = Path(args.work)
    if cache.exists():
        utts, rows, S, X = pickle.load(open(cache, 'rb'))
    else:
        keep = Path(args.stage1).expanduser().parent / 'keep_all.txt'
        t0 = time.time()
        items = load_split(w / 'render', [w / 'manifests/presets_train.jsonl', w / 'manifests/presets_eval.jsonl'], keep, 24000, 256)
        utts, rows, S = word_table(items, args.workers)
        print(f'{len(rows)} voiced words from {len(items)} lines in {time.time() - t0:.0f} s', flush=True)
        TF = text_features(items, args.stage1, args.device)
        X = np.stack([TF[utts[u]][k] for u, k in rows]).astype(np.float32)
        cache.parent.mkdir(parents=True, exist_ok=True)
        pickle.dump((utts, rows, S, X), open(cache, 'wb'))
        print(f'text features + cache in {time.time() - t0:.0f} s', flush=True)
    import json
    val_texts = {json.loads(l)['utt'][:12] for l in open(w / 'manifests/presets_eval.jsonl')}
    text = np.array([utts[u][:12] for u, _ in rows])
    is_val = np.isin(text, list(val_texts))
    Xp = PCA(32, random_state=0).fit(X[~is_val]).transform(X).astype(np.float32)   # text features for CCA / probes
    # replicates: the same word (line text, preset, segment index) at the three speeds
    key = np.array([f'{utts[u][:12]}{utts[u][17:]}#{k}' for u, k in rows])
    speed = np.array([utts[u][13:17] for u, _ in rows])
    ref = {kk: i for i, (kk, sp) in enumerate(zip(key, speed)) if sp == 'a100'}
    pairs = np.array([(ref[kk], i) for i, (kk, sp) in enumerate(zip(key, speed)) if sp != 'a100' and kk in ref])
    print(f'{len(rows)} words ({is_val.sum()} held-out); {len(pairs)} replicate pairs; shape std per DCT coef {S.std(0).round(1)} c', flush=True)
    shape = np.zeros(len(rows), np.int64)
    log = []

    def probe_gain(sel, lab):
        tr, va = sel & ~is_val, sel & is_val
        if lab[tr].min() == lab[tr].max() or va.sum() < 50:
            return 0.0
        p = LogisticRegression(max_iter=300, C=0.1).fit(Xp[tr], lab[tr])
        q = np.clip(p.predict_proba(Xp[va])[:, 1], 1e-6, 1 - 1e-6)
        y = lab[va]
        prior = np.clip(lab[tr].mean(), 1e-6, 1 - 1e-6)
        ce = -np.mean(y * np.log(q) + (1 - y) * np.log(1 - q))
        ce0 = -np.mean(y * np.log(prior) + (1 - y) * np.log(1 - prior))
        return ce0 - ce

    while shape.max() + 1 < args.max_shapes:
        best = None
        for c in range(shape.max() + 1):
            sel = shape == c
            if sel.sum() < args.min_words:
                continue
            d, rho = cca_dir(S[sel & ~is_val], Xp[sel & ~is_val])
            z = S @ d
            bump = bic_two_bumps(z[sel][::max(1, sel.sum() // 20000)])
            from sklearn.cluster import KMeans
            km = KMeans(2, n_init=3, random_state=0).fit(z[sel & ~is_val][:, None])
            lab = np.zeros(len(rows), np.int64)
            lab[sel] = km.predict(z[sel][:, None])
            sse0 = ((S[sel] - S[sel].mean(0)) ** 2).sum()
            sse1 = sum(((S[sel & (lab == j)] - S[sel & (lab == j)].mean(0)) ** 2).sum() for j in (0, 1))
            pp = pairs[sel[pairs[:, 0]] & sel[pairs[:, 1]]]
            kap = kappa(lab[pp[:, 0]], lab[pp[:, 1]]) if len(pp) > 100 else 0.0
            g = probe_gain(sel, lab)
            rec = {'shape': c, 'n': int(sel.sum()), 'cca_rho': round(rho, 3), 'two_bumps_bic': round(bump, 4),
                   'recon_gain': round(float(1 - sse1 / sse0), 3), 'kappa': round(kap, 3), 'probe_gain': round(g, 4),
                   'dir': np.round(d / np.linalg.norm(d), 2).tolist(),
                   'means': [np.round(S[sel & (lab == j)].mean(0), 0).tolist() for j in (0, 1)]}
            ok = kap >= args.kappa and g >= args.gain
            print(('  ACCEPTABLE ' if ok else '  rejected   ') + str(rec), flush=True)
            if ok and (best is None or rec['recon_gain'] * rec['n'] > best[0]['recon_gain'] * best[0]['n']):
                best = (rec, lab)
        if best is None:
            break
        rec, lab = best
        new = shape.max() + 1
        shape[(shape == rec['shape']) & (lab == 1)] = new
        log.append(rec)
        print(f"split shape {rec['shape']} -> {rec['shape']}, {new}: {np.bincount(shape).tolist()}", flush=True)

    K = shape.max() + 1
    shape_split = shape.copy()                      # the pure split tree (saved alongside)
    # lam must stay small: at 0.5 the text prior moved half the words into one text-preferred shape (and replicate
    # agreement rises trivially, since a line's renders share its text), replacing what the teacher did
    if K > 1 and args.lam > 0:                      # text-prior reassignment
        for it_ in range(3):
            P = LogisticRegression(max_iter=500, C=0.1).fit(Xp[~is_val], shape[~is_val]).predict_log_proba(Xp)
            cent = np.stack([S[shape == j].mean(0) for j in range(K)])
            cost = ((S[:, None] - cent[None]) ** 2).sum(-1) / S.var(0).sum() - args.lam * P
            new = cost.argmin(1)
            moved = np.mean(new != shape); shape = new
            pp = pairs
            agree = np.mean(shape[pp[:, 0]] == shape[pp[:, 1]])
            print(f'reassign {it_}: moved {moved:.3f}; replicate agreement {agree:.3f}; sizes {np.bincount(shape, minlength=K).tolist()}', flush=True)
    lv = pickle.load(open(Path(args.levels).expanduser(), 'rb'))
    tok_shape = {u: np.zeros(len(tc), np.int64) for u, tc in lv['token_codes'].items()}
    seg_cache = {}
    for (u, k), s in zip(rows, shape):
        name = utts[u]
        if name not in tok_shape:
            continue
        tc = lv['token_codes'][name]
        segs = seg_cache.get(name)
        if segs is None:           # prosody_codes.segments from the level codes' structure (separators are code 0)
            segs, i, n = [], 0, len(tc)
            while i < n:
                if tc[i] == 0:
                    segs.append((i, i + 1)); i += 1; continue
                j = i
                while j < n and tc[j] != 0:
                    j += 1
                segs.append((i, j)); i = j
            seg_cache[name] = segs
        a, b = segs[k]
        tok_shape[name][a:b] = s
    out = Path(args.out).expanduser()
    pickle.dump({**lv, 'mode': 'level_shape', 'n_shapes': int(K), 'token_shapes': tok_shape, 'splits': log,
                 'word_shape_split': shape_split, 'word_shape': shape, 'word_rows': rows, 'utts': utts,
                 'shape_means': [S[shape == j].mean(0).tolist() for j in range(K)]}, open(out, 'wb'))
    print(f'{K} shapes -> {out}', flush=True)


if __name__ == '__main__':
    main()
