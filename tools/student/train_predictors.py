"""Stage 1: train PhonemeNet + F0Net against teacher targets (docs/SPEC.md, Training stages).

    python -m tools.student.train_predictors --out ~/hdd/machine-learning/tts/student/stage1

Losses: L1 on log-duration (teacher frames), L1 on log-F0 over voiced frames, BCE on
voicing, L1 on standardized energy. F0Net sees encoder features length-regulated
with the teacher's durations (teacher forcing). Train: the `base` manifest, filtered
by keep.txt; validation: the held-out `eval` manifest. Reports on validation: log-
duration MAE, F0 RMSE in cents (frames voiced in both), voicing accuracy, energy MAE.
"""
import argparse
import json
import math
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

from tools.student.data import Stats, batches, collate, load_split
from tools.student.model import F0Net, PhonemeNet


def regulate(feats, frames, frame_len):
    """Batch length regulation with teacher frame counts: [N, C, L] -> [N, C, T]."""
    T = int(frame_len.max())
    out = feats.new_zeros(feats.shape[0], feats.shape[1], T)
    for i in range(feats.shape[0]):
        r = torch.repeat_interleave(feats[i], frames[i], dim=-1)
        out[i, :, :r.shape[-1]] = r[:, :T]
    return out


def masks(b, device):
    L, T = b['tokens'].shape[1], b['log_f0'].shape[1]
    tm = (torch.arange(L, device=device)[None] < b['tok_len'][:, None]).float()
    fm = (torch.arange(T, device=device)[None] < b['frame_len'][:, None]).float()
    return tm, fm


def step(phon, f0net, b, device):
    b = {k: v.to(device) for k, v in b.items()}
    tm, fm = masks(b, device)
    feats, log_dur = phon(b['tokens'], b['tok_len'])
    out = f0net(regulate(feats, b['frames'], b['frame_len']))
    lf0, vlogit, en = out[:, 0], out[:, 1], out[:, 2]
    vm = b['voiced'] * fm
    losses = {
        'dur': ((log_dur - b['log_dur']).abs() * tm).sum() / tm.sum(),
        'f0': ((lf0 - b['log_f0']).abs() * vm).sum() / vm.sum().clamp(min=1),
        'voicing': (F.binary_cross_entropy_with_logits(vlogit, b['voiced'], reduction='none') * fm).sum() / fm.sum(),
        'energy': ((en - b['energy']).abs() * fm).sum() / fm.sum(),
    }
    metrics = {
        'dur_mae_log': losses['dur'].item(),
        'energy_mae': losses['energy'].item(),
        'voicing_acc': ((((vlogit > 0).float() == b['voiced']).float() * fm).sum() / fm.sum()).item(),
    }
    both = vm * (vlogit > 0).float()
    cents = 1200 / math.log(2) * (lf0 - b['log_f0'])
    metrics['f0_rmse_cents'] = math.sqrt(((cents ** 2) * both).sum().item() / max(1.0, both.sum().item()))
    return losses, metrics


def evaluate(phon, f0net, items, stats, device, batch_frames):
    phon.eval(); f0net.eval()
    agg, n = {}, 0
    with torch.no_grad():
        for idx in batches(items, batch_frames, False, np.random.default_rng(0)):
            losses, m = step(phon, f0net, collate([items[i] for i in idx], stats), device)
            w = len(idx)
            for k, v in {**{f'loss_{k}': v.item() for k, v in losses.items()}, **m}.items():
                agg[k] = agg.get(k, 0) + v * w
            n += w
    phon.train(); f0net.train()
    return {k: v / n for k, v in agg.items()}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--train', default='base', help='manifest name(s), comma-separated')
    ap.add_argument('--sr', type=int, default=24000)
    ap.add_argument('--hop', type=int, default=256)
    ap.add_argument('--block', choices=['dense', 'rep'], default='rep')
    ap.add_argument('--epochs', type=int, default=40)
    ap.add_argument('--batch-frames', type=int, default=24000)
    ap.add_argument('--lr', type=float, default=1e-3)
    ap.add_argument('--device', default='cuda')
    args = ap.parse_args()
    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    work = Path(args.work)
    render, keep = work / 'render', work / 'render' / 'keep.txt'

    t0 = time.time()
    train = load_split(render, [work / 'manifests' / f'{m}.jsonl' for m in args.train.split(',')], keep, args.sr, args.hop)
    val = load_split(render, [work / 'manifests' / 'eval.jsonl'], keep, args.sr, args.hop)
    train_utts = {it.utt for it in train}
    val = [it for it in val if it.utt not in train_utts]
    stats = Stats(train)
    print(f'{len(train)} train / {len(val)} val utterances, '
          f'{sum(int(it.frames.sum()) for it in train) * args.hop / args.sr / 3600:.1f} h; loaded in {time.time() - t0:.0f} s', flush=True)

    device = torch.device(args.device)
    phon, f0net = PhonemeNet().to(device), F0Net(block=args.block).to(device)
    params = list(phon.parameters()) + list(f0net.parameters())
    opt = torch.optim.AdamW(params, lr=args.lr, weight_decay=1e-4)
    rng = np.random.default_rng(0)
    n_batches = len(batches(train, args.batch_frames, False, rng))
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, args.lr, total_steps=args.epochs * n_batches, pct_start=0.05)
    cfg = {**vars(args), 'stats': stats.state(), 'n_train': len(train), 'n_val': len(val)}
    (out / 'config.json').write_text(json.dumps(cfg, indent=1))
    log = open(out / 'log.jsonl', 'a')
    best = float('inf')
    for epoch in range(1, args.epochs + 1):
        te = time.time()
        tot = {}
        for idx in batches(train, args.batch_frames, True, rng):
            losses, _ = step(phon, f0net, collate([train[i] for i in idx], stats), device)
            loss = losses['dur'] + losses['f0'] + losses['voicing'] + losses['energy']
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(params, 1.0)
            opt.step(); sched.step()
            for k, v in losses.items():
                tot[k] = tot.get(k, 0) + v.item() / n_batches
        v = evaluate(phon, f0net, val, stats, device, args.batch_frames)
        score = v['loss_dur'] + v['loss_f0'] + v['loss_voicing'] + v['loss_energy']
        rec = {'epoch': epoch, 'sec': round(time.time() - te, 1), 'train': {k: round(x, 4) for k, x in tot.items()},
               'val': {k: round(x, 4) for k, x in v.items()}}
        log.write(json.dumps(rec) + '\n'); log.flush()
        print(f"epoch {epoch}: train {rec['train']} | val dur {v['dur_mae_log']:.3f} f0 {v['f0_rmse_cents']:.0f}c "
              f"voicing {v['voicing_acc']:.3f} energy {v['energy_mae']:.3f} ({rec['sec']} s)", flush=True)
        state = {'phoneme': phon.state_dict(), 'f0': f0net.state_dict(), 'config': cfg, 'epoch': epoch, 'val': v}
        torch.save(state, out / 'latest.pt')
        if score < best:
            best = score
            torch.save(state, out / 'best.pt')


if __name__ == '__main__':
    main()
