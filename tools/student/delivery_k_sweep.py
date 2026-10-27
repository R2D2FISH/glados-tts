"""How many delivery modes can the text support? A sweep for delivery_codes.py's K (and its hierarchy).

For each K (k-means on the corpus lines' style deviation, the delivery_codes space), on the 476 held-out lines:
  stability       adjusted Rand index between k-means runs with different seeds (are the boundaries real?)
  H(code)         entropy of the mode distribution (nats)
  I(code; text)   H(code) - held-out cross-entropy of a multinomial logistic regression on the line's mean-pooled
                  PhonemeNet + PL-BERT features + preset: the part of the code the text can predict
and for hierarchical codes (a coarse K, then F sub-modes inside each coarse mode):
  I(fine; text | coarse)  the same for the sub-mode given the true coarse mode: near 0 means sample it, don't
                  predict it
The useful K is the knee of I(code; text): the smallest K that holds most of it.

    python -m tools.student.delivery_k_sweep
"""
import argparse
import json
from pathlib import Path

import numpy as np
import torch
from tools.student import packed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--ks', type=int, nargs='+', default=[2, 4, 8, 16, 32, 64, 128])
    ap.add_argument('--fine', type=int, default=4, help='sub-modes per coarse mode (hierarchical rows)')
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--pcs', type=int, default=32)
    args = ap.parse_args()
    from sklearn.cluster import KMeans
    from sklearn.decomposition import PCA
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import adjusted_rand_score
    from tools.student.data import load_split
    from tools.student.k210_f0net import load as load_stage1
    from tools.student.prosody_lm import segment_features
    S = Path.home() / 'hdd/machine-learning/tts/student'
    w = Path(args.work)
    c1, phon, _, sproj = load_stage1(S / 'stage1_presets_pos/best.pt')
    keep = Path(c1['out']) / 'keep_all.txt'
    tr = load_split(w / 'render', [w / 'manifests/presets_train.jsonl'], keep, 24000, 256)
    va = load_split(w / 'render', [w / 'manifests/presets_eval.jsonl'], keep, 24000, 256)
    F_ = segment_features(tr + va, phon.eval(), sproj.eval(), torch.device('cpu'))

    def feats(it):
        f, segs = F_[it.utt]
        words = [k for k, (_, _, wd) in enumerate(segs) if wd]
        b = packed.load(S / 'teacher_latents' / f'{it.utt}.npz')['bert'].astype(np.float32)[words].mean(0)
        return np.r_[f[words, :192].mean(0), b, np.eye(5)[int(it.utt.rsplit('_p', 1)[1])]]
    X = {it.utt: feats(it) for it in tr + va}
    Xtr = np.stack([X[it.utt] for it in tr]); Xva = np.stack([X[it.utt] for it in va])
    mu, sd = Xtr.mean(0), Xtr.std(0) + 1e-6
    Xtr, Xva = (Xtr - mu) / sd, (Xva - mu) / sd
    pre = lambda u: int(u.rsplit('_p', 1)[1])
    s = {it.utt: packed.load(w / 'render/feat' / f'{it.utt}.npz')['style_s'] for it in tr + va}
    mean_s = {p: np.mean([s[it.utt] for it in tr if pre(it.utt) == p], 0) for p in range(5)}
    dev = lambda its: np.stack([s[it.utt] - mean_s[pre(it.utt)] for it in its])
    pca = PCA(args.pcs).fit(dev(tr))
    Ztr, Zva = pca.transform(dev(tr)), pca.transform(dev(va))

    def info(ytr, yva, K):
        """-> H(code) on val (train frequencies), held-out CE, I = H - CE (nats)"""
        p = np.bincount(ytr, minlength=K) + 1.0; p /= p.sum()
        H = -np.mean(np.log(p[yva]))
        clf = LogisticRegression(C=0.05, max_iter=300).fit(Xtr, ytr)
        P = np.full((len(yva), K), 1e-9); P[:, clf.classes_] = clf.predict_proba(Xva)
        ce = -np.mean(np.log(P[np.arange(len(yva)), yva] / P.sum(1)))
        return H, ce, H - ce

    print(f'{len(tr)} corpus train / {len(va)} val lines; features {Xtr.shape[1]}', flush=True)
    print('   K  stability(ARI)  H(code)  CE   I(code;text)  | hierarchical x%d: I(fine; text | coarse)' % args.fine, flush=True)
    for K in args.ks:
        kms = [KMeans(K, n_init=4, random_state=r).fit(Ztr) for r in range(3)]
        ari = np.mean([adjusted_rand_score(kms[0].labels_, kms[i].labels_) for i in (1, 2)])
        ytr, yva = kms[0].labels_, kms[0].predict(Zva)
        H, ce, I = info(ytr, yva, K)
        # fine level: F sub-modes inside each coarse mode, predicted given the true coarse mode
        fi = []
        if K <= 32:
            Itot, n = 0.0, 0
            for c in range(K):
                mtr, mva = ytr == c, yva == c
                if mtr.sum() < 4 * args.fine or mva.sum() < 3:
                    continue
                sub = KMeans(args.fine, n_init=4, random_state=0).fit(Ztr[mtr])
                ftr, fva = sub.labels_, sub.predict(Zva[mva])
                p = np.bincount(ftr, minlength=args.fine) + 1.0; p /= p.sum()
                Hf = -np.mean(np.log(p[fva]))
                clf = LogisticRegression(C=0.05, max_iter=300).fit(Xtr[mtr], ftr)
                P = np.full((mva.sum(), args.fine), 1e-9); P[:, clf.classes_] = clf.predict_proba(Xva[mva])
                cef = -np.mean(np.log(P[np.arange(mva.sum()), fva] / P.sum(1)))
                Itot += (Hf - cef) * mva.sum(); n += mva.sum()
            fi = [Itot / max(n, 1)]
        print(f'{K:4d}  {ari:13.2f}  {H:7.2f}  {ce:5.2f}  {I:11.2f}' + (f'  | {fi[0]:+.2f}' if fi else ''), flush=True)


if __name__ == '__main__':
    main()
