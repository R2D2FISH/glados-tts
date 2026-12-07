"""A word-to-word CRF on top of a FROZEN per-word melody model (2026-11-10): the model's log-probs are the emissions
(times a learned scale), a 51 x 51 transition table plus start/end scores are fit by maximum likelihood on the
teacher's lines, and lines are SAMPLED from the joint (forward filtering, backward sampling). Sampling words one at a
time from the per-word model gets each word's distribution right but not how the words move together.

    python -m tools.student.crf_sample --lm work/student/prosody_lm_level_hybrid_distill_all/best.pt \
        --out work/student/crf_level/best.pt
"""
import argparse
import itertools
import json
import pickle
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

from tools.student.data import load_split
from tools.student.k210_f0net import load as load_stage1
from tools.student.prosody_lm import ProsodyLM, WordCRF, make_batch, segment_features


def check_sampler(dev):
    """FFBS against brute-force joint probabilities on a tiny chain"""
    g = torch.Generator(device='cpu').manual_seed(0)
    crf = WordCRF(3)
    with torch.no_grad():
        crf.trans.normal_(0, 1, generator=g); crf.start.normal_(0, 1, generator=g); crf.end.normal_(0, 1, generator=g)
    E = torch.randn(1, 3, 3, generator=g); m = torch.ones(1, 3, dtype=torch.bool)
    p = {}
    for s in itertools.product(range(3), repeat=3):
        sc = crf.start[s[0]] + crf.end[s[2]] + sum(E[0, t, s[t]] for t in range(3)) + crf.trans[s[0], s[1]] + crf.trans[s[1], s[2]]
        p[s] = float(sc)
    z = np.logaddexp.reduce(list(p.values())); p = {k: np.exp(v - z) for k, v in p.items()}
    draws = crf.sample(E.expand(40000, -1, -1).contiguous(), m.expand(40000, -1).contiguous(), g)
    emp = {}
    for r in draws.tolist(): emp[tuple(r)] = emp.get(tuple(r), 0) + 1
    err = max(abs(emp.get(k, 0) / 40000 - v) for k, v in p.items())
    print(f'sampler check: max |empirical - exact| joint probability {err:.4f} (27 outcomes, 40k draws)', flush=True)
    assert err < 0.01


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--lm', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--distill-manifest', default='distill_books_all')
    ap.add_argument('--n-distill', type=int, default=60000)
    ap.add_argument('--epochs', type=int, default=6)
    ap.add_argument('--lr', type=float, default=0.02)
    args = ap.parse_args()
    dev = torch.device('cuda'); check_sampler(dev)
    ck = torch.load(Path(args.lm).expanduser(), map_location='cpu', weights_only=False); c = ck['config']
    c1, phon, _, sproj = load_stage1(c['stage1'])
    phon, sproj = phon.to(dev).eval(), sproj.to(dev).eval()
    lm = ProsodyLM(c['in_dim'], c['n_codes'], c['d'], c['layers'], c['hidden'], ar=not c['no_ar'], prefill=not c.get('no_prefill'),
                   arch=c['arch']).to(dev).eval()
    lm.load_state_dict(ck['model'], strict=False)
    cb = pickle.load(open(Path(c['codes']).expanduser(), 'rb')); codes = cb['token_codes']
    w = Path(args.work); t0 = time.time()
    train = load_split(w / 'render', [w / 'manifests/presets_train.jsonl'], None, 24000, 256)
    ex = sorted(load_split(w / 'render_distill', [w / 'manifests' / f'{args.distill_manifest}.jsonl'], None, 24000, 256), key=lambda it: it.utt)
    pval, ex = ex[:2000], ex[2000:2000 + args.n_distill]          # the prose val split used throughout stays held out
    items = [it for it in train + ex + pval if it.utt in codes]
    F_ = segment_features(items, phon, sproj, dev)
    print(f'{len(items)} lines, features in {time.time() - t0:.0f} s', flush=True)
    K = c['n_codes']

    def emissions(us):
        out = []
        for s in range(0, len(us), 128):
            b = us[s:s + 128]
            x, y, lens = make_batch(b, F_, codes, dev)
            with torch.no_grad():
                lo = F.log_softmax(lm(x, torch.full_like(y.clamp(min=0), K), lens), -1)
            E, tg, mk, _ = WordCRF.words(lo, y)
            for i in range(len(b)):
                n = int(mk[i].sum())
                if n: out.append((E[i, :n].clone(), tg[i, :n].clone()))
        return out

    tr = emissions([it.utt for it in train + ex if it.utt in codes]); va = emissions([it.utt for it in pval if it.utt in codes])
    print(f'emissions: {len(tr)} train / {len(va)} prose val lines, {time.time() - t0:.0f} s', flush=True)

    def batches(data, bs=256, shuffle=False, rng=None):
        order = sorted(range(len(data)), key=lambda i: len(data[i][1]))
        bl = [order[i:i + bs] for i in range(0, len(order), bs)]
        if shuffle: rng.shuffle(bl)
        for b in bl:
            L = max(len(data[i][1]) for i in b)
            E = torch.zeros(len(b), L, K, device=dev); tg = torch.zeros(len(b), L, dtype=torch.long, device=dev)
            mk = torch.zeros(len(b), L, dtype=torch.bool, device=dev)
            for j, i in enumerate(b):
                n = len(data[i][1]); E[j, :n] = data[i][0]; tg[j, :n] = data[i][1]; mk[j, :n] = True
            yield E, tg, mk

    crf = WordCRF(K, emit_scale=True).to(dev)
    tr_b = list(batches(tr)); va_b = list(batches(va))

    def val_nll(model):
        with torch.no_grad():
            tot = n = 0
            for E, tg, mk in va_b:
                tot += float(model.nll(model.emit(E), tg, mk)) * int(mk.sum()); n += int(mk.sum())
        return tot / n
    base = val_nll(crf)
    print(f'independent words (no transitions): prose val NLL per word {base:.4f}', flush=True)
    opt = torch.optim.Adam(crf.parameters(), lr=args.lr); rng = np.random.default_rng(0)
    best = 1e9
    for ep in range(1, args.epochs + 1):
        idx = rng.permutation(len(tr_b))
        for i in idx:
            E, tg, mk = tr_b[i]
            loss = crf.nll(crf.emit(E), tg, mk)
            opt.zero_grad(); loss.backward(); opt.step()
        v = val_nll(crf)
        print(f'epoch {ep}: prose val NLL per word {v:.4f} (scale {float(crf.scale):.3f})', flush=True)
        if v < best:
            best = v
            out = Path(args.out).expanduser(); out.parent.mkdir(parents=True, exist_ok=True)
            torch.save({'crf': crf.state_dict(), 'lm': str(Path(args.lm).expanduser()), 'val_nll': v, 'base_nll': base}, out)
    print(f'best {best:.4f} vs independent {base:.4f}; saved {args.out}', flush=True)


if __name__ == '__main__':
    main()
