"""Discrete per-line delivery codes: the teacher's committed reading of a line, as one of K modes.

The teacher's prosodic style s (a diffusion sample from a fixed per-preset noise seed, steered by PL-BERT) is worth
~0.7 nats to the melody model (val CE 2.17 -> 1.48 given the exact s), but nothing predicts it from text beyond R2
~0.43 (our encoders, a ridge on PL-BERT's own pooled features), and a regressed s is the mean of the readings: "a
safe but weak bet" (the user, 2026-10-24). So, as for the word notes: commit, don't hedge. Each line's s deviation
from its preset's mean is assigned to one of K k-means modes; the melody model is conditioned on the mode, the
sentence encoder predicts a distribution over modes, and inference commits to one (prosody_lm --deliv-codes).

Fit on the corpus lines (GLaDOS's own delivery modes; the prose sits elsewhere in style space), in the top-32 PCA
space of the deviation; every line (prose included) gets its nearest mode. Reported: cluster sizes, the share of
the corpus val lines' deviation the centroid explains (R2, the delivery_r2 definition), presets per mode.

    python -m tools.student.delivery_codes --k 16 64 --out ~/hdd/machine-learning/tts/student/deliv_codes
writes <out>_k<K>.pkl: {'k', 'code': {utt: int}, 'centroids' [K, 128] (deviation space), 'mean_s', 'pca'}

--hier C F (delivery_k_sweep.py, 2026-10-24: k-means boundaries are stable up to 8 modes (ARI 0.99) and arbitrary
past 16; inside 8 coarse modes a 4-way split still holds +0.37 nats the text predicts): C coarse modes, F sub-modes
k-means'd inside each; leaf code = coarse * F + fine, written to <out>_h<C>x<F>.pkl with 'hier': (C, F).
"""
import argparse
import json
import pickle
import time
from pathlib import Path

import numpy as np
from tools.student import packed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--k', type=int, nargs='+', default=[16, 64])
    ap.add_argument('--out', required=True)
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--distill-manifest', default='distill_books_all')
    ap.add_argument('--pcs', type=int, default=32)
    ap.add_argument('--hier', type=int, nargs=2, metavar=('C', 'F'), help='hierarchical codes instead of --k')
    args = ap.parse_args()
    from sklearn.cluster import KMeans
    from sklearn.decomposition import PCA
    w = Path(args.work)
    utts = lambda m: [json.loads(l)['utt'] for l in open(w / 'manifests' / f'{m}.jsonl', encoding='utf-8')]
    sets = {'train': ('render', utts('presets_train')), 'val': ('render', utts('presets_eval')),
            'prose': ('render_distill', utts(args.distill_manifest))}
    t0 = time.time()
    s, dom = {}, {}
    for name, (render, us) in sets.items():
        for u in us:
            f = w / render / 'feat' / f'{u}.npz'
            if packed.exists(f):
                s[u] = packed.load(f)['style_s'].astype(np.float32); dom[u] = name
    print(f'{len(s)} lines ({sum(d == "train" for d in dom.values())} corpus train, {sum(d == "val" for d in dom.values())} '
          f'val, {sum(d == "prose" for d in dom.values())} prose), {time.time() - t0:.0f} s', flush=True)
    pre = {u: int(u.rsplit('_p', 1)[1]) for u in s}
    tr = [u for u in s if dom[u] == 'train']
    va = [u for u in s if dom[u] == 'val']
    mean_s = {p: np.mean([s[u] for u in tr if pre[u] == p], 0) for p in sorted(set(pre[u] for u in tr))}
    dev = {u: s[u] - mean_s[pre[u]] for u in s}
    pca = PCA(args.pcs).fit(np.stack([dev[u] for u in tr]))
    print(f'top {args.pcs} PCs hold {pca.explained_variance_ratio_.sum():.2f} of the corpus deviation variance', flush=True)
    Z = {u: pca.transform(dev[u][None])[0] for u in s}
    allu = list(s)
    if args.hier:
        C, Fn = args.hier
        km = KMeans(C, n_init=8, random_state=0).fit(np.stack([Z[u] for u in tr]))
        coarse = dict(zip(allu, km.predict(np.stack([Z[u] for u in allu])).astype(int).tolist()))
        code, cents = {}, np.zeros((C * Fn, args.pcs), np.float32)
        for c in range(C):
            mem = [u for u in tr if coarse[u] == c]
            sub = KMeans(Fn, n_init=8, random_state=0).fit(np.stack([Z[u] for u in mem]))
            cents[c * Fn:(c + 1) * Fn] = sub.cluster_centers_
            ua = [u for u in allu if coarse[u] == c]
            for u, f in zip(ua, sub.predict(np.stack([Z[u] for u in ua]))):
                code[u] = c * Fn + int(f)
        cent = pca.inverse_transform(cents)
        yva = np.stack([dev[u] for u in va])
        r2 = 1 - ((cent[[code[u] for u in va]] - yva) ** 2).sum() / (yva ** 2).sum()
        size = np.bincount([code[u] for u in tr], minlength=C * Fn)
        print(f'hier {C}x{Fn}: leaf centroid R2 {r2:.3f} on val; corpus leaf sizes min/median/max {size.min()}/'
              f'{int(np.median(size))}/{size.max()}', flush=True)
        with open(f'{Path(args.out).expanduser()}_h{C}x{Fn}.pkl', 'wb') as f:
            pickle.dump({'k': C * Fn, 'hier': (C, Fn), 'code': code, 'centroids': cent.astype(np.float32),
                         'mean_s': mean_s, 'pca': (pca.components_, pca.mean_), 'r2_val': float(r2)}, f)
        print(f'  -> {args.out}_h{C}x{Fn}.pkl', flush=True)
        return
    for K in args.k:
        km = KMeans(K, n_init=8, random_state=0).fit(np.stack([Z[u] for u in tr]))
        lab = km.predict(np.stack([Z[u] for u in allu]))
        code = dict(zip(allu, lab.astype(int).tolist()))
        cent = pca.inverse_transform(km.cluster_centers_)                     # back to the 128-d deviation
        yva = np.stack([dev[u] for u in va])
        r2 = 1 - ((cent[[code[u] for u in va]] - yva) ** 2).sum() / (yva ** 2).sum()
        size = np.bincount([code[u] for u in tr], minlength=K)
        psize = np.bincount([code[u] for u in allu if dom[u] == 'prose'], minlength=K)
        print(f'K={K}: centroid explains R2 {r2:.3f} of the val lines\' deviation; corpus sizes min/median/max '
              f'{size.min()}/{int(np.median(size))}/{size.max()}; prose spread over {(psize > 0).sum()} modes, '
              f'top mode {psize.max() / psize.sum():.0%} of prose', flush=True)
        per = np.zeros((5, K), int)
        for u in tr:
            per[pre[u], code[u]] += 1
        print('  modes used per preset (>= 2% of its lines):', [int((per[p] / max(per[p].sum(), 1) >= 0.02).sum()) for p in range(5)], flush=True)
        with open(f'{Path(args.out).expanduser()}_k{K}.pkl', 'wb') as f:
            pickle.dump({'k': K, 'code': code, 'centroids': cent.astype(np.float32), 'mean_s': mean_s,
                         'pca': (pca.components_, pca.mean_), 'r2_val': float(r2)}, f)
        print(f'  -> {args.out}_k{K}.pkl', flush=True)


if __name__ == '__main__':
    main()
