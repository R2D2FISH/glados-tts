"""Stage 3a: fine-tune F0Net against a per-feature swap discriminator (docs/HANDOFF-student.md, session 4).

    python -m tools.student.train_swapd --out ~/hdd/machine-learning/tts/student/stage3_swapd \
        --init ~/hdd/machine-learning/tts/student/stage1_presets_pos/best.pt

The discriminator sees the decoder's input contours (log-F0, voicing, energy; prepared and smoothed the way
the decoder gets them) in which each channel is independently a patchwork of teacher and student segments, and
predicts per channel and per frame which is the student's. F0Net is trained to make its segments pass as the
teacher's, on top of the stage-1 L1 losses. Unlike stage 1's whole-contour GAN (wiggly), the judgement is local
and per feature: "this energy dip doesn't fit the phonemes and the pitch around it". PhonemeNet and StyleProj
stay frozen (the stage-2 decoder was trained on their features). Teacher durations throughout (teacher forcing);
the swap is therefore at the teacher's timing. Saves a stage-1-format checkpoint per epoch.
"""
import argparse
import json
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from tools.student.adv import LF0_MEAN, LF0_STD
from tools.student.data import Stats, batches, collate, load_split, use_preset_centroids
from tools.student.model import POS_CH, STYLE_CH, F0Net, PhonemeNet, StyleProj, position_channels, smooth_f0, style_channels
from tools.student.train_predictors import evaluate, regulate, shape_loss, masks

CH = ('pitch', 'voicing', 'energy')


class SwapD(nn.Module):
    """[N, 3, T] contours + [N, C, T] text features -> [N, 3, T] logits (1 = student) per channel."""

    def __init__(self, cond_ch, ch=128, layers=6):
        super().__init__()
        self.cond = nn.Conv1d(cond_ch, ch // 2, 1)
        self.inp = nn.Conv1d(3 + ch // 2, ch, 5, padding=2)
        self.convs = nn.ModuleList(nn.Conv1d(ch, ch, 5, padding=2 * 2 ** (i % 4), dilation=2 ** (i % 4)) for i in range(layers))
        self.out = nn.Conv1d(ch, 3, 3, padding=1)

    def forward(self, x, cond, mask):
        h = F.leaky_relu(self.inp(torch.cat([x, self.cond(cond)], 1)), 0.2) * mask
        for c in self.convs:
            h = h + F.leaky_relu(c(h), 0.2) * mask
        return self.out(h)


def interp_unvoiced(lf0, voiced, fm):
    """Differentiable np.interp over unvoiced frames: [N, T] log-F0, using the (teacher) voicing mask."""
    N, T = lf0.shape
    t = torch.arange(T, device=lf0.device).expand(N, T)
    v = (voiced > 0.5) & (fm > 0)
    prev = torch.where(v, t, torch.full_like(t, -1)).cummax(1).values
    nxt = torch.where(v, t, torch.full_like(t, T)).flip(1).cummin(1).values.flip(1)
    has_p, has_n = prev >= 0, nxt < T
    p, n = prev.clamp(min=0), nxt.clamp(max=T - 1)
    a, b = lf0.gather(1, p), lf0.gather(1, n)
    w = ((t - p).float() / (n - p).clamp(min=1).float())
    out = torch.where(has_p & has_n, a + (b - a) * w, torch.where(has_p, a, b))
    anyv = v.any(1, keepdim=True)
    return torch.where(anyv, out, torch.full_like(lf0, 5.0))


def decoder_contours(lf0, vlogit, en, voiced, fm, hard_soft=True):
    """Decoder-input recipe (train_decoder.teacher_f0e / model.decoder_f0e), differentiable:
    log-F0 interpolated over the teacher's unvoiced frames, voicing as a +-4 logit (straight-through for the
    student), energy; smooth_f0; normalised for the discriminator. -> [N, 3, T]"""
    lf = interp_unvoiced(lf0, voiced, fm)
    if hard_soft:
        soft = 4 * torch.tanh(vlogit / 2)
        v = soft + (4 * torch.sign(vlogit) - soft).detach()
    else:
        v = vlogit
    x = smooth_f0(torch.stack([lf, v, en], 1))
    x = torch.stack([(x[:, 0] - LF0_MEAN) / LF0_STD, x[:, 1] / 4, x[:, 2]], 1)
    return x * fm[:, None]


def swap_masks(N, T, fm, rng, device, p_all=0.25, seg=(6, 48)):
    """[N, 3, T] in [0, 1]: 1 where the student's channel is used. Per sample and channel: all student
    (p_all), else alternating segments of random length; 3-frame crossfades at the seams."""
    m = np.zeros((N, 3, T), np.float32)
    for i in range(N):
        for c in range(3):
            if rng.random() < p_all:
                m[i, c] = 1
                continue
            t, s = 0, rng.random() < 0.5
            while t < T:
                L = int(rng.integers(seg[0], seg[1] + 1))
                m[i, c, t:t + L] = s
                t, s = t + L, not s
    m = torch.from_numpy(m).to(device)
    m = F.avg_pool1d(F.pad(m, (1, 1), mode='replicate'), 3, 1)
    return m * fm[:, None]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--init', required=True, help='stage-1 checkpoint (PhonemeNet/StyleProj frozen from it)')
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--epochs', type=int, default=6)
    ap.add_argument('--batch-frames', type=int, default=24000)
    ap.add_argument('--lr', type=float, default=1e-4)
    ap.add_argument('--d-lr', type=float, default=2e-4)
    ap.add_argument('--d-ch', type=int, default=128, help='discriminator width (a 256-wide D at lr 1e-3 starts to separate energy; 128 at 2e-4 does not)')
    ap.add_argument('--adv', type=float, default=0.3, help='generator swap-loss weight')
    ap.add_argument('--ch-w', default='1,1,1', help='per-channel generator weights pitch,voicing,energy')
    ap.add_argument('--rec', type=float, default=1.0, help='weight of the stage-1 L1 losses')
    ap.add_argument('--d-warmup', type=int, default=300, help='discriminator-only steps before the generator term')
    ap.add_argument('--device', default='cuda')
    args = ap.parse_args()
    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    device = torch.device(args.device)
    ck = torch.load(Path(args.init).expanduser(), map_location='cpu', weights_only=False)
    c1 = ck['config']
    use_preset_centroids(c1['preset_centroids'])
    work = Path(args.work)
    render = work / 'render'
    kept = Path(c1['out']) / 'keep_all.txt'
    t0 = time.time()
    train = load_split(render, [work / 'manifests' / f'{m}.jsonl' for m in c1['train'].split(',')], kept, c1['sr'], c1['hop'])
    val = load_split(render, [work / 'manifests' / f"{c1['val']}.jsonl"], kept, c1['sr'], c1['hop'])
    tu = {it.utt for it in train}
    val = [it for it in val if it.utt not in tu]
    stats = Stats.__new__(Stats)
    stats.e_mean, stats.e_std = c1['stats']['e_mean'], c1['stats']['e_std']
    print(f'{len(train)} train / {len(val)} val; loaded in {time.time() - t0:.0f} s', flush=True)

    phon = PhonemeNet(noise_dim=c1.get('noise', 0)).to(device)
    f0net = F0Net(block=c1['block'], style_ch=STYLE_CH, dropout=c1.get('dropout', 0.0), pos_ch=POS_CH if c1.get('pos') else 0).to(device)
    film = dict(film_f0=(len(f0net.blocks), f0net.inp.out_channels), film_dur=(len(phon.dur), phon.dur_in.out_channels)) if c1.get('film') else {}
    sproj = StyleProj(**film).to(device)
    phon.load_state_dict(ck['phoneme']); f0net.load_state_dict(ck['f0']); sproj.load_state_dict(ck['style_proj'])
    phon.eval(); sproj.eval()
    for p in list(phon.parameters()) + list(sproj.parameters()):
        p.requires_grad_(False)
    d = SwapD(f0net.inp.in_channels, ch=args.d_ch).to(device)
    opt = torch.optim.AdamW(f0net.parameters(), lr=args.lr, weight_decay=c1.get('wd', 1e-4))
    d_opt = torch.optim.AdamW(d.parameters(), lr=args.d_lr, betas=(0.5, 0.9), weight_decay=1e-4)
    chw = torch.tensor([float(x) for x in args.ch_w.split(',')], device=device)[None, :, None]
    rng = np.random.default_rng(0)
    cfg = {**c1, 'out': str(out), 'stage3': {**vars(args)}}
    (out / 'config.json').write_text(json.dumps(cfg, indent=1))
    log = open(out / 'log.jsonl', 'a')

    def forward(b):
        tm, fm = masks(b, device)
        with torch.no_grad():
            s_phon, s_frame = sproj(b['style'])
            films = sproj.films(b['style'])
            feats, _ = phon(b['tokens'], b['tok_len'], s_phon, films.get('dur'))
            x = regulate(feats, b['frames'], b['frame_len'])
            x = torch.cat([x, style_channels(s_frame, x.shape[-1])], 1)
            if f0net.inp.in_channels == x.shape[1] + POS_CH:
                x = torch.cat([x, position_channels(b['tokens'], b['frames'], x.shape[-1])], 1)
        o = f0net(x, films.get('f0'))
        return x, fm, o

    def swap_batch(b, x, fm, o):
        stu = decoder_contours(o[:, 0], o[:, 1], o[:, 2], b['voiced'], fm)
        tea = decoder_contours(b['log_f0'], torch.where(b['voiced'] > 0.5, 4.0, -4.0), b['energy'], b['voiced'], fm, False)
        m = swap_masks(x.shape[0], x.shape[-1], fm, rng, device)
        return stu, tea, m

    def d_stats(logit, m, fm):
        hard = (m > 0.5).float()
        acc = (((logit > 0).float() == hard).float() * fm[:, None]).sum((0, 2)) / fm.sum()
        return acc

    step_n = 0
    for epoch in range(1, args.epochs + 1):
        te, tot, nb = time.time(), {}, 0
        f0net.train()
        for idx in batches(train, args.batch_frames, True, rng):
            b = {k: v.to(device) for k, v in collate([train[i] for i in idx], stats).items()}
            x, fm, o = forward(b)
            lf0, vlogit, en = o[:, 0], o[:, 1], o[:, 2]
            vm = b['voiced'] * fm
            rec = ((lf0 - b['log_f0']).abs() * vm).sum() / vm.sum().clamp(min=1) \
                + ((en - b['energy']).abs() * fm).sum() / fm.sum() \
                + 3.0 * shape_loss(lf0, b['log_f0'], vm)
            vloss = (F.binary_cross_entropy_with_logits(vlogit, b['voiced'], reduction='none') * fm).sum() / fm.sum()
            stu, tea, m = swap_batch(b, x, fm, o)
            mix = m * stu + (1 - m) * tea
            mask = fm[:, None]
            # discriminator: which frames of each channel are the student's
            dl_ = d(mix.detach(), x, mask)
            dl = (F.binary_cross_entropy_with_logits(dl_, m, reduction='none') * mask).sum() / (3 * fm.sum())
            d_opt.zero_grad(set_to_none=True); dl.backward(); d_opt.step()
            # generator: the student's frames should read as the teacher's
            loss = args.rec * rec + vloss
            if step_n >= args.d_warmup:
                gl_ = d(mix, x, mask)
                g = (F.binary_cross_entropy_with_logits(gl_, torch.zeros_like(gl_), reduction='none') * m * chw).sum() / m.sum().clamp(min=1)
                loss = loss + args.adv * g
            else:
                g = torch.zeros(())
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(f0net.parameters(), 1.0)
            opt.step()
            acc = d_stats(dl_.detach(), m, fm)
            for k, v in {'rec': rec.item(), 'voicing': vloss.item(), 'd': dl.item(), 'g': float(g),
                         **{f'dacc_{c}': acc[i].item() for i, c in enumerate(CH)}}.items():
                tot[k] = tot.get(k, 0) + v
            nb += 1; step_n += 1
            if step_n % 200 == 0:
                print(f'  step {step_n}: ' + ' '.join(f'{k} {v / nb:.3f}' for k, v in tot.items()), flush=True)
        # validation: stage-1 metrics + discriminator accuracy on all-student vs teacher contours
        v = evaluate(phon, f0net, val, stats, device, args.batch_frames, sproj)
        phon.eval(); f0net.eval()     # evaluate() leaves both in train mode
        vacc, vn = torch.zeros(3, device=device), 0
        with torch.no_grad():
            for idx in batches(val, args.batch_frames, False, np.random.default_rng(1)):
                b = {k: v_.to(device) for k, v_ in collate([val[i] for i in idx], stats).items()}
                x, fm, o = forward(b)
                stu, tea, m = swap_batch(b, x, fm, o)
                lo = d(m * stu + (1 - m) * tea, x, fm[:, None])
                vacc += d_stats(lo, m, fm) * len(idx); vn += len(idx)
        vacc = (vacc / vn).tolist()
        rec_ = {'epoch': epoch, 'sec': round(time.time() - te, 1), 'train': {k: round(x / nb, 4) for k, x in tot.items()},
                'val': {**{k: round(x, 4) for k, x in v.items()}, **{f'dacc_{c}': round(a, 4) for c, a in zip(CH, vacc)}}}
        log.write(json.dumps(rec_) + '\n'); log.flush()
        print(f"epoch {epoch}: f0 {v['f0_rmse_cents']:.0f}c voicing {v['voicing_acc']:.3f} energy {v['energy_mae']:.3f} "
              f"spread f0 {v['f0_spread_ratio']:.2f} en {v['en_spread_ratio']:.2f} | val D acc "
              + ' '.join(f'{c} {a:.3f}' for c, a in zip(CH, vacc)) + f" ({rec_['sec']} s)", flush=True)
        torch.save({'phoneme': phon.state_dict(), 'f0': f0net.state_dict(), 'style_proj': sproj.state_dict(),
                    'config': cfg, 'epoch': epoch, 'val': rec_['val'], 'swapd': d.state_dict()}, out / f'epoch_{epoch:02d}.pt')


if __name__ == '__main__':
    main()
