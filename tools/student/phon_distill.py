"""Shallower PhonemeNet encoder, distilled from the current one (trimming ablation, 2026-10-29).

PhonemeNet's 6 ConvBlocks at 192 are 666K of its 1.1M. A student with `--blocks` of them (warm-started from the teacher's
embedding, first blocks and BiLSTM) is trained to reproduce the teacher's 192-channel output features, which F0Net,
TuneGRU and the decoder all read unchanged. Durations come from the adopted 48-wide branch (dur_distill.py, frozen) run on
the student's features and are trained against the teacher's log-durations. Same block type as now, so the device code
(glados-k210 ttsrun phon.rs) only runs fewer layers.

    python -m tools.student.phon_distill STAGE1_CKPT DUR_CKPT OUT_DIR [--blocks 3] [--steps 30000]

--f0-w > 0 (2026-10-30): also match the frozen F0Net's output (log-F0 on the teacher's voiced frames, voicing logit,
energy) on both feature sets, aligned with the teacher's durations. The feature loss treats every channel alike; the
melody depends on the few directions F0Net reads, and edge-case lines are where a small feature error turns into a
wandering contour. --init fine-tunes an earlier student (e.g. the feature-only one).
"""
import argparse
import json
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

from tools.paths import DATA
from tools.student import packed
from tools.student.data import load_item, student_frames
from tools.student.dur_distill import DurNet
from tools.student.k210_f0net import load as load_stage1
from tools.student.model import POS_CH, PhonemeNet, position_channels, style_channels


@torch.no_grad()
def targets(phon, sproj, items, dev):
    """per line: tokens, s_phon [dim], style MLP h [256], teacher features fp16 [dim, L], teacher log_dur [L]"""
    out = []
    for it in items:
        tok = torch.as_tensor(it.tokens, device=dev)[None]
        st = torch.as_tensor(it.style, device=dev)[None]
        s_phon, _ = sproj(st)
        x, ld = phon(tok, None, s_phon, sproj.films(st).get('dur'))
        out.append((it.tokens, s_phon[0].cpu(), sproj.mlp(st)[0].cpu(), x[0].half().cpu(), ld[0].float().cpu(), torch.as_tensor(it.style)))
    return out


def batch(data, idx, dev):
    L = max(len(data[i][0]) for i in idx)
    tok = torch.zeros(len(idx), L, dtype=torch.long); m = torch.zeros(len(idx), L, dtype=torch.bool)
    x = torch.zeros(len(idx), data[idx[0]][3].shape[0], L); ld = torch.zeros(len(idx), L)
    for j, i in enumerate(idx):
        t, _, _, f, d = data[i][:5]; n = len(t)
        tok[j, :n] = torch.as_tensor(t); m[j, :n] = True; x[j, :, :n] = f.float(); ld[j, :n] = d
    lens = m.sum(1)
    sp = torch.stack([data[i][1] for i in idx]); h = torch.stack([data[i][2] for i in idx])
    st = torch.stack([data[i][5] for i in idx])
    return tok.to(dev), lens, m.to(dev), sp.to(dev), h.to(dev), x.to(dev), ld.to(dev), st.to(dev)


def f0_of(f0net, sproj, feats, tok, lens, ld, st, sr=24000, hop=256):
    """frozen F0Net on [N, dim, L] features, aligned with the teacher's durations (exp(ld) rounded, as at inference)
    -> [N, 3, T] raw output, [N, T] frame mask"""
    _, s_frame = sproj(st); films = sproj.films(st).get('f0')
    ins, frs = [], []
    for j in range(feats.shape[0]):
        n = int(lens[j])
        fr = torch.as_tensor(student_frames(np.round(np.exp(ld[j, :n].detach().cpu().numpy())).clip(min=1).astype(np.int64), sr, hop), device=feats.device)
        frs.append(fr)
    T = max(int(fr.sum()) for fr in frs)
    fm = torch.zeros(feats.shape[0], T, dtype=torch.bool, device=feats.device)
    for j, fr in enumerate(frs):
        n, t = len(fr), int(fr.sum())
        al = F.pad(torch.repeat_interleave(feats[j, :, :n], fr, dim=-1), (0, T - t))[None]
        x = torch.cat([al, style_channels(s_frame[j:j + 1], T)], 1)
        if f0net.inp.in_channels == x.shape[1] + POS_CH:
            x = torch.cat([x, position_channels(tok[j:j + 1, :n], fr[None], T)], 1)
        ins.append(x); fm[j, :t] = True
    return f0net(torch.cat(ins), films), fm


def f0_loss(raw_s, raw_t, fm):
    """log-F0 L1 in cents on the teacher's voiced frames + voicing-logit and energy L1 (scaled down)"""
    v = fm & (raw_t[:, 1] > 0)
    lc = ((raw_s[:, 0] - raw_t[:, 0]).abs() * 1200 / np.log(2))[v].mean() if v.any() else raw_s.new_zeros(())
    lv = (raw_s[:, 1] - raw_t[:, 1]).abs()[fm].mean()
    le = (raw_s[:, 2] - raw_t[:, 2]).abs()[fm].mean()
    return lc, lv, le


def train_mode(stu):
    """train mode with BatchNorm frozen at the teacher's running statistics (padded batches would skew batch stats)"""
    stu.train()
    for mod in stu.modules():
        if isinstance(mod, torch.nn.BatchNorm1d):
            mod.eval()


@torch.no_grad()
def evaluate(stu, durnet, data, sd, dev, f0net=None, sproj=None, sr=24000, hop=256):
    stu.eval(); err, exact, fabs, cents = [], [], [], []
    for t, sp, h, f, ld, sty in data:
        x, _ = stu(torch.as_tensor(t, device=dev)[None], None, sp[None].to(dev))
        e = (x[0].cpu() - f.float()) / sd[:, None]
        err.append(float((e ** 2).mean()))
        s = durnet(x, h[None].to(dev))[0].cpu()
        ft = student_frames(np.round(np.exp(ld.numpy())).clip(min=1).astype(np.int64), sr, hop)
        fs = student_frames(np.round(np.exp(s.numpy())).clip(min=1).astype(np.int64), sr, hop)
        exact.append(fs == ft); fabs.append(np.abs(fs - ft))
        if f0net is not None:
            tk = torch.as_tensor(t, device=dev)[None]; ln = torch.tensor([len(t)]); ldd = ld[None].to(dev); s1 = sty[None].to(dev)
            rs, fm = f0_of(f0net, sproj, x, tk, ln, ldd, s1)
            rt, _ = f0_of(f0net, sproj, f.float()[None].to(dev), tk, ln, ldd, s1)
            cents.append(float(f0_loss(rs, rt, fm)[0]))
    train_mode(stu)
    extra = {'f0_cents': round(float(np.mean(cents)), 2)} if cents else {}
    return {'feat_nrmse': round(float(np.sqrt(np.mean(err))), 4), 'dur_exact': round(float(np.concatenate(exact).mean()), 4),
            'dur_frames_abs': round(float(np.concatenate(fabs).mean()), 4), **extra}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('stage1')
    ap.add_argument('dur')
    ap.add_argument('out')
    ap.add_argument('--work', default=str(DATA / 'student/relabel_8x4'))
    ap.add_argument('--blocks', type=int, default=3)
    ap.add_argument('--steps', type=int, default=30000)
    ap.add_argument('--batch', type=int, default=48)
    ap.add_argument('--lr', type=float, default=5e-4)
    ap.add_argument('--dur-w', type=float, default=0.5)
    ap.add_argument('--f0-w', type=float, default=0.0, help='weight of the F0Net-output loss (per 10 cents of log-F0 error)')
    ap.add_argument('--init', help='start from this phon_distill best.pt instead of the teacher warm start')
    args = ap.parse_args()
    dev = 'cuda'
    out = Path(args.out).expanduser(); out.mkdir(parents=True, exist_ok=True)
    _, phon, f0net, sproj = load_stage1(args.stage1)
    phon, sproj, f0net = phon.to(dev).eval(), sproj.to(dev).eval(), f0net.to(dev).eval()
    f0net.requires_grad_(False); sproj.requires_grad_(False)
    dk = torch.load(Path(args.dur).expanduser(), map_location='cpu', weights_only=False)
    durnet = DurNet(phon.dim, dk['config']['width'], dk['config']['blocks']).to(dev).eval(); durnet.load_state_dict(dk['dur'])
    durnet.requires_grad_(False)
    work = Path(args.work)
    split = lambda n: [it for it in (load_item(work / 'render/feat' / f"{json.loads(l)['utt']}.npz", 24000, 256)
                                     for l in open(work / f'manifests/{n}.jsonl') if packed.exists(work / 'render/feat' / f"{json.loads(l)['utt']}.npz"))
                       if it is not None]
    tr, va = targets(phon, sproj, split('presets_train'), dev), targets(phon, sproj, split('presets_eval'), dev)
    sd = torch.cat([d[3].float() for d in tr[:2000]], 1).std(1).clamp(min=1e-3)      # per-channel scale of the targets
    sdd = sd.to(dev)[None, :, None]
    print(f'train {len(tr)} val {len(va)}', flush=True)
    # student: the teacher's embedding, first `blocks` ConvBlocks and BiLSTM; its own duration branch is unused (tiny)
    stu = PhonemeNet(phon.dim, blocks=args.blocks, lstm=phon.lstm is not None, dur_dim=8, dur_blocks=1).to(dev)
    stu.emb.load_state_dict(phon.emb.state_dict())
    for b in range(args.blocks):
        stu.enc[b].load_state_dict(phon.enc[b].state_dict())
    if phon.lstm is not None:
        stu.lstm.load_state_dict(phon.lstm.state_dict())
    if args.init:
        stu.load_state_dict(torch.load(Path(args.init).expanduser(), map_location='cpu', weights_only=False)['phon'])
    n_enc = sum(p.numel() for n, p in stu.named_parameters() if not n.startswith('dur'))
    print(f'student encoder params {n_enc:,} (teacher {sum(p.numel() for n, p in phon.named_parameters() if not n.startswith("dur")):,})', flush=True)
    params = [p for n, p in stu.named_parameters() if not n.startswith('dur')]
    opt = torch.optim.AdamW(params, args.lr, weight_decay=1e-5)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, args.lr, total_steps=args.steps, pct_start=0.05)
    order = np.argsort([len(d[0]) for d in tr])                  # length buckets: little padding for the convs to see
    rng = np.random.default_rng(0); best = None; log = open(out / 'log.jsonl', 'a')
    train_mode(stu)
    fz = (f0net, sproj) if args.f0_w else (None, None)
    print('step 0', evaluate(stu, durnet, va, sd, dev, *fz), flush=True)
    for step in range(1, args.steps + 1):
        k = int(rng.integers(len(order) - args.batch)); idx = order[k:k + args.batch]
        tok, lens, m, sp, h, x_t, ld_t, st = batch(tr, idx, dev)
        x, _ = stu(tok, lens, sp)
        mm = m[:, None, :].float()
        lf = (((x - x_t) / sdd) ** 2 * mm).sum() / (mm.sum() * x.shape[1])
        ldur = (durnet(x * mm, h) - ld_t).abs()[m].mean()
        loss = lf + args.dur_w * ldur
        if args.f0_w:
            rs, fm = f0_of(f0net, sproj, x * mm, tok, lens, ld_t, st)
            with torch.no_grad():
                rt, _ = f0_of(f0net, sproj, x_t, tok, lens, ld_t, st)
            lc, lv, le = f0_loss(rs, rt, fm)
            loss = loss + args.f0_w * (lc / 10 + 0.1 * lv + le)
        opt.zero_grad(set_to_none=True); loss.backward()
        torch.nn.utils.clip_grad_norm_(params, 5.0); opt.step(); sched.step()
        if step % 2500 == 0 or step == args.steps:
            ev = evaluate(stu, durnet, va, sd, dev, *fz)
            rec = {'step': step, 'feat': round(float(lf), 4), 'dur': round(float(ldur), 4),
                   **({'f0_c': round(float(lc), 2)} if args.f0_w else {}), **ev}
            print(rec, flush=True); log.write(json.dumps(rec) + '\n'); log.flush()
            score = ev.get('f0_cents', ev['feat_nrmse'])
            if best is None or score < best:
                best = score
                torch.save({'phon': stu.state_dict(), 'config': vars(args), 'step': step, 'eval': ev}, out / 'best.pt')


if __name__ == '__main__':
    main()
