"""Narrow duration branch for PhonemeNet, distilled from the current one (trimming ablation, 2026-10-29).

The duration branch (dur_in 192 -> W, 3 ConvBlocks at W with per-preset FiLM, dur_out) is 173K of PhonemeNet's 1.1M at
W = 128; sanoTTS's whole duration model is 36K. Same structure at a smaller W, trained on the frozen PhonemeNet's features
to reproduce its log-durations (per-line targets, computed one line at a time so batch padding can't leak into them).
FiLM comes from StyleProj's frozen style MLP through a new zero-initialised linear (precomputed per preset on the device).

    python -m tools.student.dur_distill STAGE1_CKPT OUT_DIR [--width 48] [--steps 20000]
    -> OUT_DIR/best.pt {'dur': state, 'config'}, eval: frames |diff|, exact %, line length error vs the current branch
"""
import argparse
import json
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from tools.paths import DATA
from tools.student import packed
from tools.student.data import load_item, student_frames
from tools.student.k210_f0net import load as load_stage1
from tools.student.model import ConvBlock


class DurNet(nn.Module):
    def __init__(self, dim=192, width=48, blocks=3):
        super().__init__()
        self.width, self.blocks = width, blocks
        self.dur_in = nn.Conv1d(dim, width, 1)
        self.dur = nn.Sequential(*[ConvBlock(width, 'relu') for _ in range(blocks)])
        self.dur_out = nn.Conv1d(width, 1, 1)
        self.film = nn.Linear(256, blocks * 2 * width)            # on StyleProj.mlp(style); gamma = 1 + delta
        nn.init.zeros_(self.film.weight); nn.init.zeros_(self.film.bias)

    def films(self, h):
        v = self.film(h).view(-1, self.blocks, 2, self.width, 1)
        return [(1 + v[:, b, 0], v[:, b, 1]) for b in range(self.blocks)]

    def forward(self, x, h):                                       # [N, dim, L], [N, 256] -> [N, L]
        d = self.dur_in(x)
        for blk, fm in zip(self.dur, self.films(h)):
            d = blk(d, fm)
        return self.dur_out(d).squeeze(1)


@torch.no_grad()
def targets(phon, sproj, items, dev):
    """per line: (features fp16 [dim, L], teacher log_dur [L], style MLP h [256])"""
    out = []
    for it in items:
        tok = torch.as_tensor(it.tokens, device=dev)[None]
        st = torch.as_tensor(it.style, device=dev)[None]
        s_phon, _ = sproj(st)
        x, ld = phon(tok, None, s_phon, sproj.films(st).get('dur'))
        out.append((x[0].half().cpu(), ld[0].float().cpu(), sproj.mlp(st)[0].float().cpu()))
    return out


def batch(data, idx, dev):
    L = max(data[i][0].shape[1] for i in idx)
    x = torch.zeros(len(idx), data[idx[0]][0].shape[0], L)      # zero padding = the convs' own padding on the device
    t = torch.zeros(len(idx), L); m = torch.zeros(len(idx), L, dtype=torch.bool)
    for j, i in enumerate(idx):
        f, ld, _ = data[i]; n = f.shape[1]
        x[j, :, :n] = f.float(); t[j, :n] = ld; m[j, :n] = True
    h = torch.stack([data[i][2] for i in idx])
    return x.to(dev), t.to(dev), m.to(dev), h.to(dev)


@torch.no_grad()
def evaluate(net, data, items, dev, sr=24000, hop=256):
    net.eval(); d_abs, exact, tot, ref = [], [], [], []
    for (f, ld, h), it in zip(data, items):
        s = net(f.float()[None].to(dev), h[None].to(dev))[0].cpu()
        dt = np.round(np.exp(ld.numpy())).clip(min=1).astype(np.int64)
        ds = np.round(np.exp(s.numpy())).clip(min=1).astype(np.int64)
        ft, fs = student_frames(dt, sr, hop), student_frames(ds, sr, hop)
        d_abs.append(np.abs(fs - ft)); exact.append(fs == ft); ref.append(np.abs(ft - it.frames)); tot.append(fs.sum() / max(1, ft.sum()) - 1)
    net.train()
    return {'frames_abs': round(float(np.concatenate(d_abs).mean()), 4), 'exact': round(float(np.concatenate(exact).mean()), 4),
            'len_err_pct': round(100 * float(np.abs(tot).mean()), 3),
            'current_vs_teacher_abs': round(float(np.concatenate(ref).mean()), 4)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('stage1')
    ap.add_argument('out')
    ap.add_argument('--work', default=str(DATA / 'student/relabel_8x4'))
    ap.add_argument('--width', type=int, default=48)
    ap.add_argument('--blocks', type=int, default=3)
    ap.add_argument('--steps', type=int, default=20000)
    ap.add_argument('--batch', type=int, default=64)
    ap.add_argument('--lr', type=float, default=2e-3)
    ap.add_argument('--len-w', type=float, default=0.3, help='weight of the line-length term (log total duration)')
    args = ap.parse_args()
    dev = 'cuda'
    out = Path(args.out).expanduser(); out.mkdir(parents=True, exist_ok=True)
    _, phon, _, sproj = load_stage1(args.stage1)
    phon, sproj = phon.to(dev).eval(), sproj.to(dev).eval()
    work = Path(args.work)
    split = lambda n: [it for it in (load_item(work / 'render/feat' / f"{json.loads(l)['utt']}.npz", 24000, 256)
                                     for l in open(work / f'manifests/{n}.jsonl') if packed.exists(work / 'render/feat' / f"{json.loads(l)['utt']}.npz"))
                       if it is not None]
    tr_items, va_items = split('presets_train'), split('presets_eval')
    print(f'train {len(tr_items)} val {len(va_items)}', flush=True)
    tr, va = targets(phon, sproj, tr_items, dev), targets(phon, sproj, va_items, dev)
    net = DurNet(phon.dim, args.width, args.blocks).to(dev)
    print('params', sum(p.numel() for p in net.parameters()) - net.film.weight.numel() - net.film.bias.numel(), '(+ FiLM, precomputed per preset)', flush=True)
    opt = torch.optim.AdamW(net.parameters(), args.lr, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, args.lr, total_steps=args.steps, pct_start=0.05)
    rng = np.random.default_rng(0); best = None; log = open(out / 'log.jsonl', 'a')
    for step in range(1, args.steps + 1):
        x, t, m, h = batch(tr, rng.integers(len(tr), size=args.batch), dev)
        s = net(x, h)
        l1 = (s - t).abs()[m].mean()
        tot = lambda z: torch.logsumexp(z.masked_fill(~m, -1e9), 1)
        loss = l1 + args.len_w * (tot(s) - tot(t)).abs().mean()
        opt.zero_grad(set_to_none=True); loss.backward(); opt.step(); sched.step()
        if step % 2000 == 0 or step == args.steps:
            ev = evaluate(net, va, va_items, dev)
            rec = {'step': step, 'l1': round(float(l1), 4), **ev}
            print(rec, flush=True); log.write(json.dumps(rec) + '\n'); log.flush()
            if best is None or ev['frames_abs'] < best:
                best = ev['frames_abs']
                torch.save({'dur': net.state_dict(), 'config': vars(args), 'step': step, 'eval': ev}, out / 'best.pt')


if __name__ == '__main__':
    main()
