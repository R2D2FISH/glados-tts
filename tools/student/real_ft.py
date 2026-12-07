"""Final fine-tune on the real GLaDOS lines (2026-10-31, the user: "a final low lr pass of just the real GLaDOS lines ...
you can pull real strong structure out of that space compared to the extrapolation"). Data: tools/corpus/real_prep.py
(teacher-aligned durations, the teacher's pitch extractor) and real_codes.py (word levels in the melody codebook).

Stage `melody`: the word melody model (prosody_lm, hybrid) on her real word codes, cross-entropy on the words, a share
of every batch replayed from the distillation lines (so it keeps their range of text). Held-out real lines score it
(CE, top-1, within one 50-cent bin) and a distillation hold-out watches for forgetting. Saved in prosody_lm's own
checkpoint format (Melody, web_export load it unchanged).

GPU-resident: rows and targets are computed once and kept on the GPU; the loop only syncs to log.

    python -m tools.student.real_ft --stage melody --out DIR [--epochs 8] [--lr 5e-5] [--replay 0.15]
"""
import argparse
import json
import pickle
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

from tools.paths import DATA, fix
from tools.student.data import load_split
from tools.student.eval_f0_words import load as load_coded
from tools.student.full_student import Melody
from tools.student.prosody_codes import FIRST
from tools.student.prosody_lm import segment_features

S = DATA / 'student'


def targets(segs, token_codes):
    """per segment: the word's code, -100 for separators"""
    return np.array([int(token_codes[a]) if w else -100 for a, b, w in segs], np.int64)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--stage', choices=['melody'], default='melody')
    ap.add_argument('--out', required=True)
    ap.add_argument('--real', default=str(S / 'real_lines'))
    ap.add_argument('--real-codes', default=str(S / 'codes_level50_real.pkl'))
    ap.add_argument('--level', default=str(S / 'stage3_level_oracle/epoch_04.pt'))
    ap.add_argument('--lm', default=str(S / 'prosody_lm_level_hybrid_distill_all/best.pt'))
    ap.add_argument('--distill-codes', default=str(S / 'codes_level50_distill_all.pkl'))
    ap.add_argument('--distill-work', default=str(DATA / 'corpus_work'))
    ap.add_argument('--n-replay', type=int, default=4000, help='distillation lines in the replay pool')
    ap.add_argument('--replay', type=float, default=0.15, help='share of each batch from the replay pool')
    ap.add_argument('--epochs', type=int, default=8)
    ap.add_argument('--batch', type=int, default=32)
    ap.add_argument('--lr', type=float, default=5e-5)
    args = ap.parse_args()
    dev = torch.device('cuda')
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    (out / 'config.json').write_text(json.dumps(vars(args), indent=1))
    phon, _, sproj, cb, _ = load_coded(args.level, dev)
    ck = torch.load(Path(args.lm).expanduser(), map_location='cpu', weights_only=False)
    lm = Melody(args.lm, cb, dev).lm
    real = Path(args.real)
    rcodes = pickle.load(open(args.real_codes, 'rb'))['token_codes']
    tr = load_split(real / 'render', [real / 'manifests/real_train.jsonl'], None, 24000, 256)
    va = load_split(real / 'render', [real / 'manifests/real_val.jsonl'], None, 24000, 256)
    dcodes = pickle.load(open(args.distill_codes, 'rb'))['token_codes']
    dw = Path(args.distill_work)
    rng = np.random.default_rng(0)
    pool = []
    for sub, man in (('render_distill', 'distill_books'), ('render', 'presets_train')):
        p = dw / 'manifests' / f'{man}.jsonl'
        if p.exists():
            us = [json.loads(l)['utt'] for l in open(p)]
            pool += [(dw / sub, u) for u in us if u in dcodes]
    rng.shuffle(pool)
    from tools.student.data import load_item
    from tools.student import packed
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

    def prep(items, codes):
        f = segment_features(items, phon, sproj, dev)
        return [(torch.from_numpy(f[it.utt][0]).to(dev), torch.from_numpy(targets(f[it.utt][1], codes[it.utt])).to(dev)) for it in items]

    with torch.no_grad():
        R, V, P, DV = prep(tr, rcodes), prep(va, rcodes), prep(rep, dcodes), prep(dval, dcodes)

    def batch(pairs):
        L = max(x.shape[0] for x, _ in pairs)
        x = torch.stack([F.pad(a, (0, 0, 0, L - a.shape[0])) for a, _ in pairs])
        y = torch.stack([F.pad(b, (0, L - b.shape[0]), value=-100) for _, b in pairs])
        return x, y, [a.shape[0] for a, _ in pairs]

    def logits(x, lens):
        return lm(x, torch.full(x.shape[:2], lm.n_codes, dtype=torch.long, device=dev), lens)

    @torch.no_grad()
    def score(data):
        lm.eval()
        ce, n, top1, near = 0.0, 0, 0, 0
        for i in range(0, len(data), 64):
            x, y, lens = batch(data[i:i + 64])
            lo = logits(x, lens)
            m = y >= 0
            ce += float(F.cross_entropy(lo[m], y[m], reduction='sum')); n += int(m.sum())
            p = lo.argmax(-1)
            top1 += int((p == y)[m].sum())
            near += int(((p - y).abs() <= 1)[m & (y >= FIRST)].sum() + ((p == y) & m & (y < FIRST)).sum())
        lm.train()
        return {'ce': round(ce / n, 4), 'top1': round(top1 / n, 4), 'within1': round(near / n, 4)}

    opt = torch.optim.AdamW(lm.parameters(), args.lr, weight_decay=0.01)
    n_rep = max(1, int(round(args.batch * args.replay)))
    log = open(out / 'log.jsonl', 'a')
    s0 = {'epoch': 0, 'real': score(V), 'distill': score(DV)}
    print(json.dumps(s0), flush=True); log.write(json.dumps(s0) + '\n')
    best = s0['real']['ce']
    steps = max(1, len(R) // (args.batch - n_rep))
    lm.train()
    for ep in range(1, args.epochs + 1):
        t0 = time.time()
        perm = torch.randperm(len(R)).tolist()
        acc = None
        for s in range(steps):
            idx = perm[s * (args.batch - n_rep):(s + 1) * (args.batch - n_rep)]
            pairs = [R[i] for i in idx] + [P[int(j)] for j in rng.integers(len(P), size=n_rep)]
            x, y, lens = batch(pairs)
            lo = logits(x, lens)
            m = y >= 0
            loss = F.cross_entropy(lo[m], y[m])
            opt.zero_grad(set_to_none=True); loss.backward()
            torch.nn.utils.clip_grad_norm_(lm.parameters(), 1.0); opt.step()
            acc = loss.detach() if acc is None else acc + loss.detach()
        rec = {'epoch': ep, 'train_ce': round(float(acc / steps), 4), 'real': score(V), 'distill': score(DV), 'sec': round(time.time() - t0, 1)}
        print(json.dumps(rec), flush=True); log.write(json.dumps(rec) + '\n'); log.flush()
        if rec['real']['ce'] < best:
            best = rec['real']['ce']
            torch.save({**ck, 'model': lm.state_dict(), 'real_ft': rec}, out / 'best.pt')
    print(f'best real held-out CE {best:.4f} (start {s0["real"]["ce"]})', flush=True)


if __name__ == '__main__':
    main()
