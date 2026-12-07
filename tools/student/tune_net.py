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

    python -m tools.student.tune_net --out work/student/tune_net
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
from tools.paths import DATA
from tools.student import packed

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

    def forward(self, tok, f0e, phon=None):
        x = self.inp(torch.cat([self.emb(tok).transpose(1, 2), self.feats(f0e)], 1))
        for b, n in zip(self.blocks, self.norms):
            x = x + b(n(x))
        return MAX_CORR * torch.tanh(self.out(x)[:, 0] / MAX_CORR * 10)

    def tune(self, tok, f0e, phon=None):
        """f0e with its log-F0 row corrected (voiced frames only)"""
        corr = self(tok, f0e, phon) / CENTS
        out = f0e.clone(); out[:, 0] = torch.where(f0e[:, 1] > 0, f0e[:, 0] + corr, f0e[:, 0])
        return out


class TuneGRU(nn.Module):
    """Streaming TuneNet: per-frame inputs -> 1x1 projection + LayerNorm -> causal GRU -> bounded cents, the output
    delayed `look` frames (it sees that much of the future; the input is zero past the line's end). No whole-line
    statistics, so it runs frame by frame. With phon_dim the frame inputs are PhonemeNet's aligned features (line
    context from its BiLSTM, and the preset style) instead of a token embedding."""

    def __init__(self, ch=64, look=10, phon_dim=0):
        super().__init__()
        self.look, self.phon_dim = look, phon_dim
        self.emb = None if phon_dim else nn.Embedding(N_TOK, 32)
        self.inp = nn.Conv1d((phon_dim or 32) + 6, ch, 1)
        self.norm = nn.LayerNorm(ch)
        self.gru = nn.GRU(ch, ch, batch_first=True)
        self.out = nn.Linear(ch, 1)
        nn.init.zeros_(self.out.weight); nn.init.zeros_(self.out.bias)

    def forward(self, tok, f0e, phon=None):
        a = phon if self.phon_dim else self.emb(tok).transpose(1, 2)
        x = F.pad(self.inp(torch.cat([a, TuneNet.feats(f0e)], 1)), (0, self.look))
        y, _ = self.gru(self.norm(x.transpose(1, 2)))
        return MAX_CORR * torch.tanh(self.out(y)[:, self.look:, 0] / MAX_CORR * 10)

    tune = TuneNet.tune


def frame_tokens(z, T, sr=24000, hop=256):
    fr = student_frames(z['dur'], sr, hop)
    tok = np.repeat(z['tokens'].astype(np.int64), fr)
    return np.pad(tok, (0, max(0, T - len(tok))), mode='edge')[:T]


def load_split(utts, feat_dir, ref_dir):
    out = []
    for u in utts:
        p = feat_dir / f'{u}.npz'
        if not packed.exists(p) or not packed.exists(ref_dir / f'{u}.npy'):
            continue
        z = packed.load(p); f = z['f0e'].astype(np.float32); T = f.shape[1]
        r = packed.load(ref_dir / f'{u}.npy'); r = np.pad(r, (0, max(0, T - len(r))))[:T].astype(np.float32)
        out.append((frame_tokens(z, T), f, r, (z['tokens'].astype(np.int64), z['dur'], p)))
    return out


def batch(items, device):
    T = max(it[1].shape[1] for it in items)
    tok = np.zeros((len(items), T), np.int64); f0e = np.zeros((len(items), 3, T), np.float32); ref = np.zeros((len(items), T), np.float32)
    for i, (t, f, r, _) in enumerate(items):
        n = f.shape[1]; tok[i, :n] = t; f0e[i, :, :n] = f; ref[i, :n] = r
    return [torch.from_numpy(a).to(device) for a in (tok, f0e, ref)]


def losses(model, tok, f0e, ref, grid_w, phase_w=0.0, delta_w=0.0, phon=None):
    """L1 in cents (voiced in both) + grid_w * snap-to-grid on loud frames (the original loss) + phase_w * the teacher's
    position relative to the grid (1 - cos(2 pi (out - teacher) / 100): on a note where it snaps, between notes where
    it glides) + delta_w * L1 of the frame-to-frame change against the teacher's (snap speed, overshoot)."""
    corr = model(tok, f0e, phon)
    v = (f0e[:, 1] > 0) & (ref > 0)
    cin = (f0e[:, 0] - A440) * CENTS
    cref = (torch.log(ref.clamp(min=1)) - A440) * CENTS
    tgt = cref - cin
    l1 = ((corr - tgt.clamp(-MAX_CORR, MAX_CORR)).abs() * v).sum() / v.sum().clamp(min=1)
    e = f0e[:, 2]
    em = torch.where(v, e, torch.full_like(e, -1e9))
    loud = v & (e > em.median(dim=1, keepdim=True).values)
    cout = cin + corr
    grid = ((1 - torch.cos(2 * math.pi * cout / 100)) * loud).sum() / loud.sum().clamp(min=1)
    extra = torch.zeros((), device=corr.device)
    if phase_w:
        extra = extra + phase_w * ((1 - torch.cos(2 * math.pi * (cout - cref) / 100)) * v).sum() / v.sum().clamp(min=1)
    if delta_w:
        v2 = v[:, 1:] & v[:, :-1]
        dd = ((cout[:, 1:] - cout[:, :-1]) - (cref[:, 1:] - cref[:, :-1])).abs().clamp(max=200)
        extra = extra + delta_w * (dd * v2).sum() / v2.sum().clamp(min=1)
    return l1, grid, corr, cout, loud, extra


@torch.no_grad()
def evaluate(model, val, device, phon_fn=None):
    """Val L1 (identity = no correction), and on loud voiced frames: R (grid snapping, cents mod 100 mean resultant
    length) of the output and the teacher, split into held (teacher within 10 c/frame over +-2 frames) and moving frames;
    hist_tv: total variation between the output's and the teacher's cents-mod-100 histograms (20 bins); phase: mean
    1 - cos of the output's offset to the teacher mod 100."""
    model.eval()
    e_id, e_m, n = 0.0, 0.0, 0
    zs = {k: [] for k in ('out', 'ref', 'out_h', 'ref_h', 'out_m', 'ref_m')}
    ph = []
    for i in range(0, len(val), 32):
        items = val[i:i + 32]
        tok, f0e, ref = batch(items, device)
        phon = phon_fn(items, f0e.shape[-1]) if phon_fn else None
        l1, _, corr, cout, loud, _ = losses(model, tok, f0e, ref, 0, phon=phon)
        v = (f0e[:, 1] > 0) & (ref > 0)
        cref = (torch.log(ref.clamp(min=1)) - A440) * CENTS; cin = (f0e[:, 0] - A440) * CENTS
        e_id += ((cin - cref).abs() * v).sum().item(); e_m += ((cout - cref).abs() * v).sum().item(); n += v.sum().item()
        sl = F.pad((cref[:, 2:] - cref[:, :-2]).abs() / 2, (1, 1), value=1e9)
        held = loud & (sl < 10) & F.pad(sl[:, 1:] < 10, (0, 1), value=False) & F.pad(sl[:, :-1] < 10, (1, 0), value=False)
        mov = loud & ~held
        for k, m in (('', loud), ('_h', held), ('_m', mov)):
            zs['out' + k].append(cout[m].cpu()); zs['ref' + k].append(cref[m].cpu())
        ph.append((1 - torch.cos(2 * math.pi * (cout - cref) / 100))[v].cpu())
    R = lambda z: round(abs(torch.exp(2j * math.pi * torch.cat(z).double() / 100).mean().item()), 3)
    hist = lambda z: np.histogram(np.mod(torch.cat(z).double().numpy() + 50, 100) - 50, 20, (-50, 50))[0] / max(1, sum(len(x) for x in z))
    model.train()
    return {'l1_identity': round(e_id / n, 2), 'l1': round(e_m / n, 2), 'R_out': R(zs['out']), 'R_teacher': R(zs['ref']),
            'R_out_held': R(zs['out_h']), 'R_teacher_held': R(zs['ref_h']), 'R_out_moving': R(zs['out_m']), 'R_teacher_moving': R(zs['ref_m']),
            'held_frac': round(sum(len(x) for x in zs['ref_h']) / max(1, sum(len(x) for x in zs['ref'])), 3),
            'hist_tv': round(0.5 * float(np.abs(hist(zs['out']) - hist(zs['ref'])).sum()), 3), 'phase': round(torch.cat(ph).mean().item(), 4)}


def phon_features(stage1, device):
    """-> fn(items, T): PhonemeNet's aligned features ([N, 192, T], frozen) with the line's preset style, as the decoder
    gets them (train_decoder.Encoder at the line's own durations)."""
    from tools.student.data import load_item
    from tools.student.k210_f0net import load
    from tools.student.train_decoder import Encoder
    _, phon, _, sproj = load(stage1)
    enc = Encoder(phon.eval(), sproj.eval(), device)
    cache = {}

    def fn(items, T):
        its = []
        for it in items:
            p = it[3][2]
            if p not in cache:
                cache[p] = load_item(p, 24000, 256)
            its.append(cache[p])
        with torch.no_grad():
            fs = enc(its)
        out = torch.zeros(len(items), fs[0].shape[0], T, device=device)
        for i, f in enumerate(fs):
            m = min(T, f.shape[1], items[i][1].shape[1]); out[i, :, :m] = f[:, :m]
        return out
    return fn


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--feat', default=str(DATA / 'student/relabel_8x4/render/feat'))
    ap.add_argument('--ref', default=str(DATA / 'student/f0_refined_relabel'))
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--steps', type=int, default=20000)
    ap.add_argument('--batch', type=int, default=48)
    ap.add_argument('--lr', type=float, default=1e-3)
    ap.add_argument('--grid-w', type=float, default=10.0)
    ap.add_argument('--phase-w', type=float, default=0.0, help='teacher grid-position term (with --grid-w 0: the teacher-matching loss)')
    ap.add_argument('--delta-w', type=float, default=0.0, help='frame-to-frame change L1 against the teacher')
    ap.add_argument('--arch', choices=['conv', 'gru'], default='conv')
    ap.add_argument('--ch', type=int, default=128)
    ap.add_argument('--look', type=int, default=10, help='gru: frames of lookahead')
    ap.add_argument('--phon', help='gru: stage-1 checkpoint; inputs are its PhonemeNet features instead of tokens')
    ap.add_argument('--eval-only', help='evaluate this checkpoint (val metrics) and exit')
    args = ap.parse_args()
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    dev = torch.device('cuda')
    rd = lambda m: [json.loads(l)['utt'] for l in open(Path(args.work) / 'manifests' / f'{m}.jsonl')]
    t0 = time.time()
    train = load_split(rd('presets_train'), Path(args.feat), Path(args.ref))
    val = load_split(rd('presets_eval'), Path(args.feat), Path(args.ref))
    print(f'loaded {len(train)} train / {len(val)} val in {time.time() - t0:.0f} s', flush=True)
    phon_fn = phon_features(args.phon, dev) if args.phon else None
    model = (TuneGRU(args.ch, args.look, 192 if args.phon else 0) if args.arch == 'gru' else TuneNet(args.ch)).to(dev)
    if args.eval_only:
        model.load_state_dict(torch.load(args.eval_only, map_location=dev, weights_only=False)['model'])
        print(json.dumps({'eval': args.eval_only, **evaluate(model, val, dev, phon_fn)}), flush=True)
        return
    print(f'{sum(p.numel() for p in model.parameters())} parameters', flush=True)
    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, args.lr, total_steps=args.steps, pct_start=0.05)
    rng = np.random.default_rng(0); log = open(out / 'log.jsonl', 'a'); best = 1e9
    print(json.dumps({'step': 0, **evaluate(model, val, dev, phon_fn)}), flush=True)
    acc = {'l1': 0.0, 'grid': 0.0, 'extra': 0.0}
    for step in range(1, args.steps + 1):
        items = [train[i] for i in rng.integers(0, len(train), args.batch)]
        tok, f0e, ref = batch(items, dev)
        phon = phon_fn(items, f0e.shape[-1]) if phon_fn else None
        l1, grid, _, _, _, extra = losses(model, tok, f0e, ref, args.grid_w, args.phase_w, args.delta_w, phon)
        loss = l1 + args.grid_w * grid + extra
        opt.zero_grad(set_to_none=True); loss.backward()
        nn.utils.clip_grad_norm_(model.parameters(), 1.0); opt.step(); sched.step()
        acc['l1'] += l1.item(); acc['grid'] += grid.item(); acc['extra'] += extra.item()
        if step % 1000 == 0:
            rec = {'step': step, 'train_l1': round(acc['l1'] / 1000, 2), 'train_grid': round(acc['grid'] / 1000, 4),
                   'train_extra': round(acc['extra'] / 1000, 4), **evaluate(model, val, dev, phon_fn)}
            acc = {'l1': 0.0, 'grid': 0.0, 'extra': 0.0}
            print(json.dumps(rec), flush=True); log.write(json.dumps(rec) + '\n'); log.flush()
            torch.save({'model': model.state_dict(), 'step': step, 'config': vars(args)}, out / 'latest.pt')
            if rec['l1'] < best:
                best = rec['l1']; torch.save({'model': model.state_dict(), 'step': step, 'config': vars(args)}, out / 'best.pt')


if __name__ == '__main__':
    main()
