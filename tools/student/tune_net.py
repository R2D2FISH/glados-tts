"""TuneNet: the pitch corrector between F0Net and the decoder, learned from the teacher.

Her real recordings are hard pitch-corrected to the A440 equal-tempered grid: on loud voiced frames, cents mod 100
bunch with mean resultant length R 0.49 (0.81 on held notes, centred +1 c). The teacher reproduces it on its own
(0.45 / 0.78 on the relabel renders) from a contour that has none (F0Net's, R 0.005), and the decoder renders whatever
contour it gets, so an untuned contour comes out impure. A hand corrector (nearest note, strength 0.9, 20 ms retune)
reached R 0.35 and won 5-2 blind against no correction but lost 0-7 to the teacher's measured pitch: the note choice,
the snaps and the ringing are the teacher's, not a nearest-note rule's.

Trained on the relabel pairs: input F0Net's contour (relabel feat f0e: log-F0, voicing, energy) and the phoneme of
each frame; target the pitch the teacher actually produced (f0_refined_relabel, stonemask on its wav). Output a
bounded correction in cents added to the contour. Loss: L1 in cents on frames voiced in both, plus a grid term
1 - cos(2 pi c / 100) on loud voiced frames (pulls a split note decision onto a note, not between two).

    python -m tools.student.tune_net --out ~/hdd/machine-learning/tts/student/tune_net
"""
import argparse
import json
import math
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from tools.student.data import student_frames

CENTS = 1200 / math.log(2)
A440 = math.log(440.0)
MAX_CORR = 150.0
N_TOK = 192


class TuneNet(nn.Module):
    """[N, T] tokens + [N, 3, T] f0e -> [N, T] correction in cents (bounded +-MAX_CORR)"""

    def __init__(self, ch=128, dil=(1, 2, 4, 8, 16, 1, 2, 4)):
        super().__init__()
        self.emb = nn.Embedding(N_TOK, 32)
        self.inp = nn.Conv1d(32 + 6, ch, 1)
        self.blocks = nn.ModuleList(nn.Sequential(nn.Conv1d(ch, ch, 5, padding=2 * d, dilation=d), nn.GELU(),
                                                  nn.Conv1d(ch, ch, 1)) for d in dil)
        self.norms = nn.ModuleList(nn.GroupNorm(1, ch) for _ in dil)
        self.out = nn.Conv1d(ch, 1, 1)
        nn.init.zeros_(self.out.weight); nn.init.zeros_(self.out.bias)

    @staticmethod
    def feats(f0e):
        c = (f0e[:, 0] - A440) * CENTS * (f0e[:, 1] > 0)                  # cents vs A440, 0 when unvoiced
        ph = 2 * math.pi * c / 100
        d = F.pad(c[:, 1:] - c[:, :-1], (1, 0)).clamp(-200, 200) / 100
        return torch.stack([c / 1200, torch.sin(ph), torch.cos(ph), (f0e[:, 1] > 0).float(), f0e[:, 2], d], 1)

    def forward(self, tok, f0e):
        x = self.inp(torch.cat([self.emb(tok).transpose(1, 2), self.feats(f0e)], 1))
        for b, n in zip(self.blocks, self.norms):
            x = x + b(n(x))
        return MAX_CORR * torch.tanh(self.out(x)[:, 0] / MAX_CORR * 10)

    def tune(self, tok, f0e):
        """f0e with its log-F0 row corrected (voiced frames only)"""
        corr = self(tok, f0e) / CENTS
        out = f0e.clone(); out[:, 0] = torch.where(f0e[:, 1] > 0, f0e[:, 0] + corr, f0e[:, 0])
        return out


def frame_tokens(z, T, sr=24000, hop=256):
    fr = student_frames(z['dur'], sr, hop)
    tok = np.repeat(z['tokens'].astype(np.int64), fr)
    return np.pad(tok, (0, max(0, T - len(tok))), mode='edge')[:T]


def load_split(utts, feat_dir, ref_dir):
    out = []
    for u in utts:
        p = feat_dir / f'{u}.npz'
        if not p.exists() or not (ref_dir / f'{u}.npy').exists():
            continue
        z = np.load(p); f = z['f0e'].astype(np.float32); T = f.shape[1]
        r = np.load(ref_dir / f'{u}.npy'); r = np.pad(r, (0, max(0, T - len(r))))[:T].astype(np.float32)
        out.append((frame_tokens(z, T), f, r))
    return out


def batch(items, device):
    T = max(it[1].shape[1] for it in items)
    tok = np.zeros((len(items), T), np.int64); f0e = np.zeros((len(items), 3, T), np.float32); ref = np.zeros((len(items), T), np.float32)
    for i, (t, f, r) in enumerate(items):
        n = f.shape[1]; tok[i, :n] = t; f0e[i, :, :n] = f; ref[i, :n] = r
    return [torch.from_numpy(a).to(device) for a in (tok, f0e, ref)]


def losses(model, tok, f0e, ref, grid_w):
    corr = model(tok, f0e)
    v = (f0e[:, 1] > 0) & (ref > 0)
    cin = (f0e[:, 0] - A440) * CENTS
    tgt = (torch.log(ref.clamp(min=1)) - A440) * CENTS - cin
    l1 = ((corr - tgt.clamp(-MAX_CORR, MAX_CORR)).abs() * v).sum() / v.sum().clamp(min=1)
    e = f0e[:, 2]
    em = torch.where(v, e, torch.full_like(e, -1e9))
    loud = v & (e > em.median(dim=1, keepdim=True).values)
    cout = cin + corr
    grid = ((1 - torch.cos(2 * math.pi * cout / 100)) * loud).sum() / loud.sum().clamp(min=1)
    return l1, grid, corr, cout, loud


@torch.no_grad()
def evaluate(model, val, device):
    model.eval()
    e_id, e_m, z_out, z_ref, n = 0.0, 0.0, [], [], 0
    for i in range(0, len(val), 32):
        tok, f0e, ref = batch(val[i:i + 32], device)
        l1, _, corr, cout, loud = losses(model, tok, f0e, ref, 0)
        v = (f0e[:, 1] > 0) & (ref > 0)
        cref = (torch.log(ref.clamp(min=1)) - A440) * CENTS; cin = (f0e[:, 0] - A440) * CENTS
        e_id += ((cin - cref).abs() * v).sum().item(); e_m += ((cout - cref).abs() * v).sum().item(); n += v.sum().item()
        z_out.append(cout[loud].cpu()); z_ref.append(cref[loud].cpu())
    R = lambda z: abs(torch.exp(2j * math.pi * torch.cat(z).double() / 100).mean().item())
    model.train()
    return {'l1_identity': round(e_id / n, 2), 'l1': round(e_m / n, 2), 'R_out': round(R(z_out), 3), 'R_teacher': round(R(z_ref), 3)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--feat', default=str(Path.home() / 'hdd/machine-learning/tts/student/relabel_8x4/render/feat'))
    ap.add_argument('--ref', default=str(Path.home() / 'hdd/machine-learning/tts/student/f0_refined_relabel'))
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--steps', type=int, default=20000)
    ap.add_argument('--batch', type=int, default=48)
    ap.add_argument('--lr', type=float, default=1e-3)
    ap.add_argument('--grid-w', type=float, default=10.0)
    args = ap.parse_args()
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    dev = torch.device('cuda')
    rd = lambda m: [json.loads(l)['utt'] for l in open(Path(args.work) / 'manifests' / f'{m}.jsonl')]
    t0 = time.time()
    train = load_split(rd('presets_train'), Path(args.feat), Path(args.ref))
    val = load_split(rd('presets_eval'), Path(args.feat), Path(args.ref))
    print(f'loaded {len(train)} train / {len(val)} val in {time.time() - t0:.0f} s', flush=True)
    model = TuneNet().to(dev)
    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, args.lr, total_steps=args.steps, pct_start=0.05)
    rng = np.random.default_rng(0); log = open(out / 'log.jsonl', 'a'); best = 1e9
    print(json.dumps({'step': 0, **evaluate(model, val, dev)}), flush=True)
    acc = {'l1': 0.0, 'grid': 0.0}
    for step in range(1, args.steps + 1):
        tok, f0e, ref = batch([train[i] for i in rng.integers(0, len(train), args.batch)], dev)
        l1, grid, *_ = losses(model, tok, f0e, ref, args.grid_w)
        loss = l1 + args.grid_w * grid
        opt.zero_grad(set_to_none=True); loss.backward()
        nn.utils.clip_grad_norm_(model.parameters(), 1.0); opt.step(); sched.step()
        acc['l1'] += l1.item(); acc['grid'] += grid.item()
        if step % 1000 == 0:
            rec = {'step': step, 'train_l1': round(acc['l1'] / 1000, 2), 'train_grid': round(acc['grid'] / 1000, 4), **evaluate(model, val, dev)}
            acc = {'l1': 0.0, 'grid': 0.0}
            print(json.dumps(rec), flush=True); log.write(json.dumps(rec) + '\n'); log.flush()
            torch.save({'model': model.state_dict(), 'step': step, 'config': vars(args)}, out / 'latest.pt')
            if rec['l1'] < best:
                best = rec['l1']; torch.save({'model': model.state_dict(), 'step': step, 'config': vars(args)}, out / 'best.pt')


if __name__ == '__main__':
    main()
