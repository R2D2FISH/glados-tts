"""real_ft.py's real-line pass for the snap + hierarchical-delivery melody model (prosody_lm_snap_dcode_h8x4).

Word targets: her settle level (50-cent bins) and upper-note/snap class (settle_peaks, snap), in the model's own
codebook. Delivery code: her real lines have no teacher style, so each line gets the leaf (of 32) under which the
current model explains her word codes best (hard EM, re-assigned every epoch). Training as in prosody_lm: level CE +
peak CE with the line's code; in dcode_null of the batches no code, and the coarse/fine heads learn the line's code from
text. A share of each batch is replayed from distillation lines (true teacher codes). Held-out real lines are scored on
the runtime path (code picked from text). Saved in prosody_lm's checkpoint format.

    python -m tools.student.real_ft_snap --out DIR [--epochs 8] [--lr 5e-5] [--replay 0.15]
"""
import argparse
import json
import pickle
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

from tools.paths import DATA
from tools.student import packed
from tools.student.data import load_item, load_split
from tools.student.eval_f0_words import load as load_coded
from tools.student.full_student import Melody
from tools.student.preview import PRESETS
from tools.student.prosody_codes import settle_peaks, level_bins, token_codes
from tools.student.prosody_lm import segment_features

S = DATA / 'student'


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--real', default=str(S / 'real_lines'))
    ap.add_argument('--level', default=str(S / 'stage3_snap_oracle/epoch_04.pt'), help='code-conditioned F0Net (features)')
    ap.add_argument('--lm', default=str(S / 'prosody_lm_snap_dcode_h8x4/best.pt'))
    ap.add_argument('--codes', default=str(S / 'codes_snap_peak_distill_all.pkl'))
    ap.add_argument('--deliv', default=str(S / 'deliv_codes_h8x4.pkl'))
    ap.add_argument('--distill-work', default=str(DATA / 'corpus_work'))
    ap.add_argument('--n-replay', type=int, default=4000)
    ap.add_argument('--replay', type=float, default=0.15)
    ap.add_argument('--dcode-null', type=float, default=0.3)
    ap.add_argument('--epochs', type=int, default=8)
    ap.add_argument('--batch', type=int, default=32)
    ap.add_argument('--lr', type=float, default=5e-5)
    args = ap.parse_args()
    dev = torch.device('cuda')
    torch.manual_seed(0)
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    (out / 'config.json').write_text(json.dumps(vars(args), indent=1))
    phon, _, sproj, fcb, _ = load_coded(args.level, dev)
    ck = torch.load(Path(args.lm).expanduser(), map_location='cpu', weights_only=False)
    cb = pickle.load(open(args.codes, 'rb'))
    lm = Melody(args.lm, fcb, dev).lm
    C, Fn = lm.dcode_hier
    K = lm.n_dcodes
    dcb = pickle.load(open(args.deliv, 'rb'))

    # her word codes in the model's codebook (as real_codes.py; cluster 3 = no preset -> median of preset medians)
    order = list(PRESETS)
    pm = {order[p]: v for p, v in cb['preset_median'].items()}
    fallback = float(np.median(list(pm.values())))
    real = Path(args.real)
    rc, rp = {}, {}
    sty = {json.loads(l)['utt']: json.loads(l)['style'] for s in ('train', 'val') for l in open(real / f'manifests/real_{s}.jsonl')}
    tr = load_split(real / 'render', [real / 'manifests/real_train.jsonl'], None, 24000, 256)
    va = load_split(real / 'render', [real / 'manifests/real_val.jsonl'], None, 24000, 256)
    pk_all = []
    for it in tr + va:
        segs, lv, pk = settle_peaks(it, pm.get(sty[it.utt], fallback), cb['snap'])
        c, _ = level_bins(lv, cb['bin'])
        rc[it.utt] = token_codes(segs, c, len(it.tokens))
        tp = np.full(len(it.tokens), -1, np.int64)
        for (a, b, _), q in zip(segs, pk):
            tp[a:b] = q
        rp[it.utt] = tp
        pk_all.append(pk[pk >= 0])
    pk_all = np.concatenate(pk_all)
    print('her peak classes', (np.bincount(pk_all, minlength=cb['n_shapes']) / len(pk_all)).round(3), flush=True)

    dw = Path(args.distill_work)
    rng = np.random.default_rng(0)
    pool = []
    for sub, man in (('render_distill', 'distill_books'), ('render', 'presets_train')):
        p = dw / 'manifests' / f'{man}.jsonl'
        if p.exists():
            us = [json.loads(l)['utt'] for l in open(p)]
            pool += [(dw / sub, u) for u in us if u in cb['token_codes'] and u in dcb['code']]
    rng.shuffle(pool)

    def load(pairs, n):
        got = []
        for d, u in pairs:
            if len(got) >= n:
                break
            if packed.exists(d / 'feat' / f'{u}.npz'):
                it = load_item(d / 'feat' / f'{u}.npz', 24000, 256)
                if it is not None:
                    got.append(it)
        return got
    rep = load(pool[:args.n_replay * 2], args.n_replay)
    dval = load(pool[args.n_replay * 2:args.n_replay * 2 + 1000], 400)
    print(f'real train {len(tr)}, real held-out {len(va)}, replay {len(rep)}, distill held-out {len(dval)}', flush=True)

    def prep(items, codes, peaks, dcode):
        f = segment_features(items, phon, sproj, dev)
        rows = []
        for it in items:
            x, segs = f[it.utt]
            y = np.array([int(codes[it.utt][a]) if w else -100 for a, b, w in segs], np.int64)
            yp = np.array([int(peaks[it.utt][a]) if w and peaks[it.utt][a] >= 0 else -100 for a, b, w in segs], np.int64)
            rows.append([torch.from_numpy(x).to(dev), torch.from_numpy(y).to(dev), torch.from_numpy(yp).to(dev), dcode(it.utt)])
        return rows

    with torch.no_grad():
        R = prep(tr, rc, rp, lambda u: -1)
        V = prep(va, rc, rp, lambda u: -1)
        P = prep(rep, cb['token_codes'], cb['token_shapes'], lambda u: int(dcb['code'][u]))
        DV = prep(dval, cb['token_codes'], cb['token_shapes'], lambda u: int(dcb['code'][u]))

    def batch(rows):
        L = max(r[0].shape[0] for r in rows)
        x = torch.stack([F.pad(r[0], (0, 0, 0, L - r[0].shape[0])) for r in rows])
        y = torch.stack([F.pad(r[1], (0, L - r[1].shape[0]), value=-100) for r in rows])
        yp = torch.stack([F.pad(r[2], (0, L - r[2].shape[0]), value=-100) for r in rows])
        return x, y, yp, [r[0].shape[0] for r in rows], torch.tensor([r[3] for r in rows], device=dev)

    def fwd(x, lens, dc):
        return lm(x, torch.full(x.shape[:2], lm.n_codes, dtype=torch.long, device=dev), lens, return_peak=True, dcode=dc)

    def word_nll(lo, pk, y, yp):      # per line: summed level + peak NLL
        a = F.cross_entropy(lo.transpose(1, 2), y, ignore_index=-100, reduction='none').sum(1)
        b = F.cross_entropy(pk.transpose(1, 2), yp, ignore_index=-100, reduction='none').sum(1)
        return a + b

    @torch.no_grad()
    def assign(rows):
        """each real line's leaf: the code that best explains her word codes under the current model"""
        lm.eval()
        for i in range(0, len(rows), 16):
            x, y, yp, lens, _ = batch(rows[i:i + 16])
            n = x.shape[0]
            xr = x.repeat_interleave(K, 0)
            lo, _, pk = fwd(xr, [l for l in lens for _ in range(K)], torch.arange(K, device=dev).repeat(n))
            nll = word_nll(lo, pk, y.repeat_interleave(K, 0), yp.repeat_interleave(K, 0)).view(n, K)
            for j, r in enumerate(rows[i:i + 16]):
                r[3] = int(nll[j].argmin())
        lm.train()
        return np.bincount([r[3] // Fn for r in rows], minlength=C)

    @torch.no_grad()
    def score(rows):
        lm.eval()
        s = dict(ce=0.0, pce=0.0, ce_code=0.0, n=0, pn=0, top1=0, dacc=0)
        for i in range(0, len(rows), 64):
            x, y, yp, lens, tru = batch(rows[i:i + 64])
            fwd(x, lens, None)
            c = lm.last_dcode_logits.argmax(-1)
            dc = c * Fn + lm.fine_logits(c).argmax(-1)            # runtime: code from text
            s['dacc'] += int((c == tru // Fn).sum())
            lo, _, pk = fwd(x, lens, dc)
            m, mp = y >= 0, yp >= 0
            s['ce'] += float(F.cross_entropy(lo[m], y[m], reduction='sum')); s['n'] += int(m.sum())
            s['pce'] += float(F.cross_entropy(pk[mp], yp[mp], reduction='sum')); s['pn'] += int(mp.sum())
            s['top1'] += int((lo.argmax(-1) == y)[m].sum())
            lo2, _, _ = fwd(x, lens, tru)
            s['ce_code'] += float(F.cross_entropy(lo2[m], y[m], reduction='sum'))
        lm.train()
        return {'ce': round(s['ce'] / s['n'], 4), 'peak_ce': round(s['pce'] / s['pn'], 4), 'top1': round(s['top1'] / s['n'], 4),
                'ce_own_code': round(s['ce_code'] / s['n'], 4), 'coarse_acc': round(s['dacc'] / len(rows), 3)}

    opt = torch.optim.AdamW(lm.parameters(), args.lr, weight_decay=0.01)
    n_rep = max(1, int(round(args.batch * args.replay)))
    log = open(out / 'log.jsonl', 'a')
    hist = assign(R + V)
    s0 = {'epoch': 0, 'her_coarse_modes': hist.tolist(), 'real': score(V), 'distill': score(DV)}
    print(json.dumps(s0), flush=True); log.write(json.dumps(s0) + '\n')
    best = s0['real']['ce'] + s0['real']['peak_ce']
    steps = max(1, len(R) // (args.batch - n_rep))
    lm.train()
    for ep in range(1, args.epochs + 1):
        t0 = time.time()
        perm = torch.randperm(len(R)).tolist()
        acc = 0.0
        for s in range(steps):
            idx = perm[s * (args.batch - n_rep):(s + 1) * (args.batch - n_rep)]
            rows = [R[i] for i in idx] + [P[int(j)] for j in rng.integers(len(P), size=n_rep)]
            x, y, yp, lens, tru = batch(rows)
            null = rng.random() < args.dcode_null
            lo, _, pk = fwd(x, lens, None if null else tru)
            loss = F.cross_entropy(lo.reshape(-1, lo.shape[-1]), y.reshape(-1), ignore_index=-100) \
                + F.cross_entropy(pk.reshape(-1, pk.shape[-1]), yp.reshape(-1), ignore_index=-100)
            if null:
                loss = loss + F.cross_entropy(lm.last_dcode_logits, tru // Fn) + F.cross_entropy(lm.fine_logits(tru // Fn), tru % Fn)
            opt.zero_grad(set_to_none=True); loss.backward()
            torch.nn.utils.clip_grad_norm_(lm.parameters(), 1.0); opt.step()
            acc += float(loss)
        hist = assign(R + V)
        rec = {'epoch': ep, 'train_loss': round(acc / steps, 4), 'her_coarse_modes': hist.tolist(), 'real': score(V),
               'distill': score(DV), 'sec': round(time.time() - t0, 1)}
        print(json.dumps(rec), flush=True); log.write(json.dumps(rec) + '\n'); log.flush()
        tot = rec['real']['ce'] + rec['real']['peak_ce']
        if tot < best:
            best = tot
            torch.save({**ck, 'model': lm.state_dict(), 'real_ft': rec}, out / 'best.pt')
    print(f'best real held-out level+peak CE {best:.4f} (start {s0["real"]["ce"] + s0["real"]["peak_ce"]:.4f})', flush=True)


if __name__ == '__main__':
    main()
