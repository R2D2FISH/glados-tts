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

from tools.student.data import Stats, batches, collate, load_split, use_preset_centroids
from tools.student.model import POS_CH, STYLE_CH, F0Net, PhonemeNet, StyleProj, position_channels, style_channels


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


SHAPE_LAGS = (1, 3, 9)


def shape_loss(lf0, target, vm):
    """L1 on log-F0 differences at several lags (frames voiced at both ends): rewards wavers where
    the teacher has them and penalises both flat lines and misplaced wiggles."""
    loss = 0
    for k in SHAPE_LAGS:
        m = vm[:, k:] * vm[:, :-k]
        d = (lf0[:, k:] - lf0[:, :-k]) - (target[:, k:] - target[:, :-k])
        loss = loss + (d.abs() * m).sum() / m.sum().clamp(min=1)
    return loss / len(SHAPE_LAGS)


def step(phon, f0net, b, device, sproj=None, noise=None):
    b = {k: v.to(device) for k, v in b.items()}
    tm, fm = masks(b, device)
    s_phon, s_frame = sproj(b['style']) if sproj is not None else (None, None)
    films = sproj.films(b['style']) if sproj is not None else {}
    feats, log_dur = phon(b['tokens'], b['tok_len'], s_phon, films.get('dur'), noise)
    aligned = regulate(feats, b['frames'], b['frame_len'])
    if s_frame is not None:
        aligned = torch.cat([aligned, style_channels(s_frame, aligned.shape[-1])], 1)
    if f0net.inp.in_channels == aligned.shape[1] + POS_CH:
        aligned = torch.cat([aligned, position_channels(b['tokens'], b['frames'], aligned.shape[-1])], 1)
    out = f0net(aligned, films.get('f0'))
    lf0, vlogit, en = out[:, 0], out[:, 1], out[:, 2]
    vm = b['voiced'] * fm
    losses = {
        'dur': ((log_dur - b['log_dur']).abs() * tm).sum() / tm.sum(),
        'f0': ((lf0 - b['log_f0']).abs() * vm).sum() / vm.sum().clamp(min=1),
        'voicing': (F.binary_cross_entropy_with_logits(vlogit, b['voiced'], reduction='none') * fm).sum() / fm.sum(),
        'energy': ((en - b['energy']).abs() * fm).sum() / fm.sum(),
        'shape': shape_loss(lf0, b['log_f0'], vm),
    }
    metrics = {
        'dur_mae_log': losses['dur'].item(),
        'energy_mae': losses['energy'].item(),
        'voicing_acc': ((((vlogit > 0).float() == b['voiced']).float() * fm).sum() / fm.sum()).item(),
    }
    both = vm * (vlogit > 0).float()
    cents = 1200 / math.log(2) * (lf0 - b['log_f0'])
    metrics['f0_rmse_cents'] = math.sqrt(((cents ** 2) * both).sum().item() / max(1.0, both.sum().item()))
    # expressiveness: per-utterance spread of the prediction vs the teacher's (1.0 = as lively)
    metrics['f0_spread_ratio'] = (_spread(lf0, vm) / _spread(b['log_f0'], vm).clamp(min=1e-4)).mean().item()
    metrics['dur_spread_ratio'] = (_spread(log_dur, tm) / _spread(b['log_dur'], tm).clamp(min=1e-4)).mean().item()
    metrics['en_spread_ratio'] = (_spread(en, fm) / _spread(b['energy'], fm).clamp(min=1e-4)).mean().item()
    aux = {'b': b, 'tm': tm, 'fm': fm, 'vm': vm, 'feats': feats, 'aligned': aligned, 'log_dur': log_dur,
           'lf0': lf0, 'en': en}
    return losses, metrics, aux


def _spread(x, m):
    n = m.sum(1).clamp(min=1)
    mu = (x * m).sum(1) / n
    return (((x - mu[:, None]) ** 2 * m).sum(1) / n).sqrt()


def evaluate(phon, f0net, items, stats, device, batch_frames, sproj=None):
    phon.eval(); f0net.eval()
    agg, n = {}, 0
    with torch.no_grad():
        for idx in batches(items, batch_frames, False, np.random.default_rng(0)):
            b = collate([items[i] for i in idx], stats)
            g = torch.Generator().manual_seed(len(agg) + n)
            z = torch.randn(len(idx), phon.noise.in_features, generator=g).to(device) if phon.noise is not None else None
            losses, m, aux = step(phon, f0net, b, device, sproj, z)
            if z is not None:      # sample diversity: a second noise draw, F0 difference in cents
                _, _, aux2 = step(phon, f0net, b, device, sproj, torch.randn_like(z))
                vm = aux['vm']
                m['f0_div_cents'] = (1200 / math.log(2) * ((aux['lf0'] - aux2['lf0']).abs() * vm).sum() / vm.sum().clamp(min=1)).item()
                m['dur_div_log'] = (((aux['log_dur'] - aux2['log_dur']).abs() * aux['tm']).sum() / aux['tm'].sum()).item()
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
    ap.add_argument('--style', action='store_true', help='condition on the teacher style vectors (docs/SPEC.md, Style presets)')
    ap.add_argument('--keep', action='append', default=[], help='extra keep lists (e.g. the style slice)')
    ap.add_argument('--val', default='eval', help='validation manifest name')
    ap.add_argument('--dropout', type=float, default=0.0, help='dropout in PhonemeNet (encoder + duration branch) and on F0Net inputs')
    ap.add_argument('--film', action='store_true', help='per-block FiLM from the style (F0Net + duration branch); folds into per-preset weights')
    ap.add_argument('--noise', type=int, default=0, help='per-utterance noise dim into PhonemeNet (for --adv)')
    ap.add_argument('--adv', type=float, default=0.0, help='adversarial loss weight (0 = off)')
    ap.add_argument('--fm', type=float, default=2.0, help='feature-matching weight (with --adv)')
    ap.add_argument('--rec', type=float, default=1.0, help='weight of the L1 dur/F0/energy losses')
    ap.add_argument('--init', help='warm-start checkpoint (missing keys, e.g. the noise layer, stay fresh)')
    ap.add_argument('--pos', action='store_true', help='frame position channels into F0Net (phoneme/word/phrase position)')
    ap.add_argument('--shape', type=float, default=0.0, help='weight of the multi-lag log-F0 difference loss')
    ap.add_argument('--wd', type=float, default=1e-4, help='AdamW weight decay')
    ap.add_argument('--preset-centroids', help='clustering.npz: condition on the preset centre, not the clip style')
    args = ap.parse_args()
    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    work = Path(args.work)
    render, keep = work / 'render', work / 'render' / 'keep.txt'

    if args.preset_centroids:
        use_preset_centroids(args.preset_centroids)
    t0 = time.time()
    keeps = [keep] + [Path(k) for k in args.keep]
    kept = Path(out / 'keep_all.txt')
    kept.write_text(''.join(open(k).read() for k in keeps if Path(k).exists()))
    train = load_split(render, [work / 'manifests' / f'{m}.jsonl' for m in args.train.split(',')], kept, args.sr, args.hop)
    val = load_split(render, [work / 'manifests' / f'{args.val}.jsonl'], kept, args.sr, args.hop)
    train_utts = {it.utt for it in train}
    val = [it for it in val if it.utt not in train_utts]
    stats = Stats(train)
    print(f'{len(train)} train / {len(val)} val utterances, '
          f'{sum(int(it.frames.sum()) for it in train) * args.hop / args.sr / 3600:.1f} h; loaded in {time.time() - t0:.0f} s', flush=True)

    device = torch.device(args.device)
    phon = PhonemeNet(dropout=args.dropout, noise_dim=args.noise).to(device)
    f0net = F0Net(block=args.block, style_ch=STYLE_CH if args.style else 0, dropout=args.dropout, pos_ch=POS_CH if args.pos else 0).to(device)
    film = dict(film_f0=(len(f0net.blocks), f0net.inp.out_channels), film_dur=(len(phon.dur), phon.dur_in.out_channels)) if args.film else {}
    sproj = StyleProj(**film).to(device) if args.style else None
    if args.init:
        ck = torch.load(Path(args.init).expanduser(), map_location=device, weights_only=False)
        w = ck['f0']['inp.weight']
        if w.shape[1] < f0net.inp.in_channels:     # new input channels (e.g. --pos) start at zero weight
            ck['f0']['inp.weight'] = torch.cat([w, w.new_zeros(w.shape[0], f0net.inp.in_channels - w.shape[1], w.shape[2])], 1)
        print('init', args.init, phon.load_state_dict(ck['phoneme'], strict=False), f0net.load_state_dict(ck['f0']),
              sproj.load_state_dict(ck['style_proj']) if sproj else '', flush=True)
    params = list(phon.parameters()) + list(f0net.parameters()) + (list(sproj.parameters()) if sproj else [])
    opt = torch.optim.AdamW(params, lr=args.lr, weight_decay=args.wd)
    if args.adv:
        from tools.student import adv
        cond_f = f0net.inp.in_channels
        d_f0 = adv.MultiScaleD(2, cond_f).to(device)
        d_dur = adv.MultiScaleD(1, phon.dim, scales=(1, 2)).to(device)
        d_params = list(d_f0.parameters()) + list(d_dur.parameters())
        d_opt = torch.optim.AdamW(d_params, lr=2e-4, betas=(0.5, 0.9), weight_decay=1e-4)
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
            losses, _, aux = step(phon, f0net, collate([train[i] for i in idx], stats), device, sproj)
            loss = args.rec * (losses['dur'] + losses['f0'] + losses['energy']) + losses['voicing'] + args.shape * losses['shape']
            if args.adv:
                b, fm_, tm = aux['b'], aux['fm'], aux['tm']
                cond_f, cond_d = aux['aligned'].detach(), aux['feats'].detach()
                real_c = adv.contour_input(b['log_f0'], b['energy'], b['voiced'], fm_)
                fake_c = adv.contour_input(aux['lf0'], aux['en'], b['voiced'], fm_)
                real_d, fake_d = (b['log_dur'] * tm)[:, None], (aux['log_dur'] * tm)[:, None]
                # discriminator step
                dl = adv.d_loss(d_f0(real_c, cond_f, fm_[:, None]), d_f0(fake_c.detach(), cond_f, fm_[:, None])) + \
                     adv.d_loss(d_dur(real_d, cond_d, tm[:, None]), d_dur(fake_d.detach(), cond_d, tm[:, None]))
                d_opt.zero_grad(set_to_none=True); dl.backward(); d_opt.step()
                # generator terms
                a1, f1 = adv.g_loss(d_f0(real_c, cond_f, fm_[:, None]), d_f0(fake_c, cond_f, fm_[:, None]))
                a2, f2 = adv.g_loss(d_dur(real_d, cond_d, tm[:, None]), d_dur(fake_d, cond_d, tm[:, None]))
                loss = loss + args.adv * (a1 + a2) + args.fm * (f1 + f2)
                for k, v in (('d', dl), ('g_adv', a1 + a2), ('g_fm', f1 + f2)):
                    losses[k] = v.detach()
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(params, 1.0)
            opt.step(); sched.step()
            for k, v in losses.items():
                tot[k] = tot.get(k, 0) + v.item() / n_batches
        v = evaluate(phon, f0net, val, stats, device, args.batch_frames, sproj)
        score = v['loss_dur'] + v['loss_f0'] + v['loss_voicing'] + v['loss_energy'] + v['loss_shape']
        rec = {'epoch': epoch, 'sec': round(time.time() - te, 1), 'train': {k: round(x, 4) for k, x in tot.items()},
               'val': {k: round(x, 4) for k, x in v.items()}}
        log.write(json.dumps(rec) + '\n'); log.flush()
        print(f"epoch {epoch}: train {rec['train']} | val dur {v['dur_mae_log']:.3f} f0 {v['f0_rmse_cents']:.0f}c "
              f"voicing {v['voicing_acc']:.3f} energy {v['energy_mae']:.3f} | spread f0 {v['f0_spread_ratio']:.2f} "
              f"dur {v['dur_spread_ratio']:.2f} en {v['en_spread_ratio']:.2f}"
              + (f" | div f0 {v['f0_div_cents']:.0f}c dur {v['dur_div_log']:.3f}" if 'f0_div_cents' in v else '')
              + f" ({rec['sec']} s)", flush=True)
        if args.adv:      # L1 scores get worse by design: keep every epoch, pick by ear
            torch.save({'phoneme': phon.state_dict(), 'f0': f0net.state_dict(), 'config': cfg, 'epoch': epoch, 'val': v,
                        'style_proj': sproj.state_dict() if sproj else None}, out / f'epoch_{epoch:02d}.pt')
        state = {'phoneme': phon.state_dict(), 'f0': f0net.state_dict(), 'config': cfg, 'epoch': epoch, 'val': v,
                 'style_proj': sproj.state_dict() if sproj else None}
        torch.save(state, out / 'latest.pt')
        if score < best:
            best = score
            torch.save(state, out / 'best.pt')


if __name__ == '__main__':
    main()
