"""Per-line delivery predictor: the teacher's within-preset prosodic style deviation (style_s minus its preset's
training mean, 128-d) from the student's own phoneme-encoder features (docs/HANDOFF-student.md, session 4: ridge on
the line's mean features + preset, held-out R2 ~0.75 on the corpus alone).

Compares the ridge with a small attention-pooled conv net over the encoder sequence, each trained on the corpus
alone and on corpus + the prosody-only distillation lines (render_distill, which also store the teacher's style).
Validation: presets_eval, same R2 as train_swapd.utterance_styles prints.

    python -m tools.student.delivery_pred --out ~/hdd/machine-learning/tts/student/delivery_pred
"""
import argparse
import json
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from tools.student.data import load_split
from tools.student.k210_f0net import load as load_stage1
from tools.student import packed
from tools.paths import DATA


class DeliveryNet(nn.Module):
    """encoder sequence [C, L] + preset -> 128-d deviation: 2 conv layers, attention pooling, MLP"""

    def __init__(self, c_in, n_preset=5, d=256, out=128, drop=0.1):
        super().__init__()
        self.pre = nn.Embedding(n_preset, d)
        self.inp = nn.Conv1d(c_in, d, 1)
        self.convs = nn.ModuleList(nn.Conv1d(d, d, 5, padding=2) for _ in range(2))
        self.norms = nn.ModuleList(nn.LayerNorm(d) for _ in range(2))
        self.att = nn.Linear(d, 4)
        self.mlp = nn.Sequential(nn.Linear(4 * d + d, d), nn.GELU(), nn.Dropout(drop), nn.Linear(d, out))
        self.drop = nn.Dropout(drop)

    def forward(self, x, mask, preset):          # x [B, C, L], mask [B, L] bool
        h = self.inp(x) + self.pre(preset)[..., None]
        for c, n in zip(self.convs, self.norms):
            h = h + self.drop(F.gelu(n(c(h).transpose(1, 2)).transpose(1, 2)))
        h = h.transpose(1, 2)                                                  # [B, L, d]
        a = self.att(h).masked_fill(~mask[..., None], -1e9).softmax(1)          # [B, L, 4]
        pooled = torch.einsum('blh,bld->bhd', a, h).flatten(1)
        return self.mlp(torch.cat([pooled, self.pre(preset)], -1))


def encode(items, phon, sproj, dev):
    out = {}
    with torch.no_grad():
        for it in items:
            tok = torch.from_numpy(it.tokens).long()[None].to(dev)
            st = torch.from_numpy(it.style)[None].to(dev)
            s_phon, _ = sproj(st)
            f, _ = phon(tok, torch.tensor([tok.shape[1]]), s_phon, sproj.films(st).get('dur'))
            out[it.utt] = f[0].half().cpu()
    return out


def r2(pred, true):
    return float(1 - ((pred - true) ** 2).sum(1).mean() / (true ** 2).sum(1).mean())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--stage1', default=str(DATA / 'student/stage1_presets_pos/best.pt'))
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--epochs', type=int, default=30)
    ap.add_argument('--batch', type=int, default=128)
    ap.add_argument('--lr', type=float, default=1e-3)
    ap.add_argument('--device', default='cuda')
    args = ap.parse_args()
    from sklearn.linear_model import Ridge
    out = Path(args.out).expanduser(); out.mkdir(parents=True, exist_ok=True)
    dev = torch.device(args.device)
    c1, phon, _, sproj = load_stage1(args.stage1)
    phon, sproj = phon.to(dev).eval(), sproj.to(dev).eval()
    w = Path(args.work); keep = Path(c1['out']) / 'keep_all.txt'
    t0 = time.time()
    train = load_split(w / 'render', [w / 'manifests/presets_train.jsonl'], keep, 24000, 256)
    val = load_split(w / 'render', [w / 'manifests/presets_eval.jsonl'], keep, 24000, 256)
    extra = load_split(w / 'render_distill', [w / 'manifests/distill_books.jsonl'], None, 24000, 256)
    src = {**{it.utt: w / 'render' for it in train + val}, **{it.utt: w / 'render_distill' for it in extra}}
    style = {u: packed.load(src[u] / 'feat' / f'{u}.npz')['style_s'].astype(np.float32) for u in src}
    pre = {u: int(u.rsplit('_p', 1)[1]) for u in src}
    mean_s = {p: np.mean([style[it.utt] for it in train if pre[it.utt] == p], 0) for p in range(5)}
    Y = {u: style[u] - mean_s[pre[u]] for u in src}
    E = encode(train + val + extra, phon, sproj, dev)
    print(f'{len(train)} train / {len(val)} val / {len(extra)} distill; encoded in {time.time() - t0:.0f} s', flush=True)
    va = [it.utt for it in val]
    yv = np.stack([Y[u] for u in va])
    sets = {'corpus': [it.utt for it in train], 'corpus+distill': [it.utt for it in train + extra]}
    res = {}
    X = lambda u: np.r_[E[u].float().mean(1).numpy(), np.eye(5)[pre[u]]]
    for name, tr in sets.items():
        rd = Ridge(alpha=1.0).fit(np.stack([X(u) for u in tr]), np.stack([Y[u] for u in tr]))
        res[f'ridge {name}'] = r2(rd.predict(np.stack([X(u) for u in va])), yv)
        print(f'ridge, {name}: val R2 {res[f"ridge {name}"]:.3f}', flush=True)
    for name, tr in sets.items():
        torch.manual_seed(0)
        net = DeliveryNet(E[tr[0]].shape[0]).to(dev)
        opt = torch.optim.AdamW(net.parameters(), args.lr, weight_decay=0.01)
        nb = (len(tr) + args.batch - 1) // args.batch
        sched = torch.optim.lr_scheduler.OneCycleLR(opt, args.lr, total_steps=args.epochs * nb, pct_start=0.05)
        ys = torch.from_numpy(np.stack([Y[u] for u in tr]).std(0) + 1e-6).to(dev)

        def batch(us):
            L = max(E[u].shape[1] for u in us)
            x = torch.zeros(len(us), E[us[0]].shape[0], L)
            m = torch.zeros(len(us), L, dtype=torch.bool)
            for i, u in enumerate(us):
                x[i, :, :E[u].shape[1]] = E[u].float(); m[i, :E[u].shape[1]] = True
            return (x.to(dev), m.to(dev), torch.tensor([pre[u] for u in us], device=dev),
                    torch.from_numpy(np.stack([Y[u] for u in us])).to(dev))

        rng = np.random.default_rng(0)
        best = -1e9
        for ep in range(1, args.epochs + 1):
            net.train()
            order = sorted(tr, key=lambda u: E[u].shape[1])
            bl = [order[i:i + args.batch] for i in range(0, len(order), args.batch)]
            rng.shuffle(bl)
            for us in bl:
                x, m, p, y = batch(us)
                loss = F.mse_loss(net(x, m, p) / ys, y / ys)
                opt.zero_grad(set_to_none=True); loss.backward(); opt.step(); sched.step()
            net.eval()
            with torch.no_grad():
                pv = np.concatenate([net(*batch(va[i:i + 256])[:3]).cpu().numpy() for i in range(0, len(va), 256)])
            s = r2(pv, yv)
            if s > best:
                best = s
                torch.save({'model': net.state_dict(), 'mean_s': mean_s, 'c_in': E[tr[0]].shape[0], 'val_r2': s},
                           out / f'net_{name.replace("+", "_")}.pt')
            print(f'net, {name}, epoch {ep}: val R2 {s:.3f}', flush=True)
        res[f'net {name}'] = best
    (out / 'results.json').write_text(json.dumps(res, indent=1))
    print(res)


if __name__ == '__main__':
    main()
