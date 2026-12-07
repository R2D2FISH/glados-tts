"""Joint fine-tune of the melody path (2026-10-31): the word melody model (prosody_lm, hybrid) -> level-conditioned
F0Net -> decoder_f0e -> TuneGRU -> decoder + head, trained end to end on the relabel corpus, whose teacher audio was
rendered with the student's own durations (so whole-pipeline output lines up frame for frame with its target).

Every stage was trained on the teacher's version of its inputs; here each learns on what its neighbours really give
it. The melody model's word levels stay hard choices (straight-through Gumbel-softmax, temperature annealed), so the
pipeline commits to one reading as at inference.

Losses on the generator:
- mel L1 and the decoder's waveform discriminators (MPD / MRD, adversarial + feature matching) on aligned crops;
- a metric critic on the measures that explained what the user heard, per utterance: A440 grid snap (cos, sin of
  the cents phase on held frames), pitch move size at 2/4/8 frames, held-note share, word-level spread and steps,
  microprosody, harmonic-to-valley ratio of harmonics 1-4 (on the crop). Real = the teacher (its measured pitch, its
  audio), fake = the pipeline. A small discriminator on that vector, plus batch moment matching (mean and spread of
  each measure against the teacher's running statistics) as the stable part;
- an anchor: cross-entropy to the frozen melody model's own choices, so the joint pass refines rather than wanders.
PhonemeNet, TuneGRU and (by default) the decoder are frozen.

GPU-resident (the CPU is slow): everything fixed per utterance is computed once at startup and kept on the GPU
(PhonemeNet features, the melody model's input rows, the anchor targets, position channels, the teacher's pitch and
its contour measures, the training audio as int16); each step is batched (padded) end to end on the GPU, and the
loop only syncs for logging. Each val step writes a report card (every measure, student vs teacher) and wavs.

    python -m tools.student.joint_ft --out DIR [--steps 6000] [--dec-lr 0]
"""
import argparse
import copy
import json
import math
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from scipy.io import wavfile

from tools.paths import DATA
from tools.student import packed
from tools.student.data import load_split
from tools.student.disc import Discriminators, MelLoss, d_loss, fm_loss, g_loss
from tools.student.eval_f0_words import load as load_coded
from tools.student.full_student import Melody
from tools.student.model import SpectralHead, make_decoder, position_channels, smooth_f0, style_channels
from tools.student.prosody_codes import FIRST, segments
from tools.student.train_decoder import synth
from tools.student.train_swapd import CODE_GAIN
from tools.student.tune_net import A440, CENTS
from tools.student.tune_render_eval import load_tuner

S = DATA / 'student'
CONTOUR = ['grid_cos', 'grid_sin', 'move2', 'move4', 'move8', 'held', 'word_spread', 'word_step', 'micro']
METRICS = CONTOUR + ['hv1', 'hv2', 'hv3', 'hv4']


def f0e_batch(raw, mask):
    """decoder_f0e for a padded batch, differentiable in log-F0 and energy, all on the GPU. raw [N, 3, T], mask [N, T]
    (frames inside each line). Voicing = raw logit > 0 (a fixed decision, as at inference) -> +-4; log-F0 linear
    across unvoiced frames between the voiced neighbours (edges hold the nearest); then smooth_f0. Past each line's
    end: unvoiced, log-F0 held."""
    N, _, T = raw.shape
    v = (raw[:, 1] > 0) & mask
    t = torch.arange(T, device=raw.device).expand(N, T)
    big = T + 1
    left = torch.where(v, t, torch.full_like(t, -1)).cummax(1).values
    right = torch.where(v, t, torch.full_like(t, big)).flip(1).cummin(1).values.flip(1)
    any_v = v.any(1, keepdim=True)
    first = torch.where(any_v, right[:, :1], torch.zeros_like(right[:, :1]))
    last = torch.where(any_v, left[:, -1:], torch.zeros_like(left[:, -1:]))
    l = torch.where(left < 0, first, left)
    r = torch.where(right >= big, last, right)
    w = torch.where(r > l, (t - l).float() / (r - l).clamp(min=1).float(), torch.zeros_like(t, dtype=torch.float))
    lf0 = raw[:, 0]
    lf = torch.gather(lf0, 1, l) * (1 - w) + torch.gather(lf0, 1, r) * w
    lf = torch.where(any_v, lf, lf0)
    x = torch.stack([lf, torch.where(v, 4.0, -4.0), raw[:, 2] * mask], 1)
    return smooth_f0(x), v


def contour_metrics(lf, v, word_id, n_words):
    """per-utterance pitch measures, batched. lf [N, T] (decoder-input log-F0), v [N, T] voiced, word_id [N, T]
    (-1 off words), n_words: max words. -> [N, len(CONTOUR)]"""
    c = (lf - A440) * CENTS
    vf = v.float()
    n = vf.sum(1).clamp(min=1)
    d = F.pad((c[:, 2:] - c[:, :-2]).abs() / 2, (1, 1), value=100.0)
    held = torch.sigmoid((10.0 - d) / 3.0) * vf
    hn = held.sum(1).clamp(min=1e-3)
    ph = 2 * math.pi * c / 100
    out = [(torch.cos(ph) * held).sum(1) / hn, (torch.sin(ph) * held).sum(1) / hn]
    for lag in (2, 4, 8):
        m = vf[:, lag:] * vf[:, :-lag]
        out.append(torch.sqrt(((c[:, lag:] - c[:, :-lag]) ** 2 * m).sum(1) / m.sum(1).clamp(min=1) + 1e-6) / 100)
    out.append(held.sum(1) / n)
    # word levels: voiced mean cents per word (scatter), their spread and mean step
    wid = word_id.clamp(min=0)
    wm = vf * (word_id >= 0).float()
    sw = torch.zeros(c.shape[0], n_words, device=c.device).scatter_add(1, wid, c * wm)
    cw = torch.zeros(c.shape[0], n_words, device=c.device).scatter_add(1, wid, wm)
    have = cw > 0
    lv = sw / cw.clamp(min=1)
    k = have.float().sum(1).clamp(min=1)
    mu = (lv * have).sum(1) / k
    out.append(torch.sqrt(((lv - mu[:, None]) ** 2 * have).sum(1) / k + 1e-6) / 100)
    pair = have[:, 1:] & have[:, :-1]
    out.append(((lv[:, 1:] - lv[:, :-1]).abs() * pair).sum(1) / pair.float().sum(1).clamp(min=1) / 100)
    sm = F.avg_pool1d(F.pad(c[:, None], (4, 4), mode='replicate'), 9, 1)[:, 0]
    out.append(torch.sqrt((((c - sm) ** 2) * vf).sum(1) / n + 1e-6) / 10)
    return torch.stack(out, 1)


def harm_valley(y, f0, v, sr, hop):
    """harmonic-to-valley ratio (dB / 10) of harmonics 1-4, batched: y [N, L] audio, f0 [N, T'] Hz, v [N, T'] voiced
    -> [N, 4], averaged over voiced loud frames"""
    nfft = 2048
    Z = torch.stft(y, nfft, hop, window=torch.hann_window(nfft, device=y.device), center=True, return_complex=True)
    P = Z.abs() ** 2 + 1e-10                                        # [N, bins, frames]
    T = min(P.shape[2], f0.shape[1])
    P, f0, v = P[:, :, :T], f0[:, :T], v[:, :T]
    e = 10 * torch.log10(P.sum(1))
    m = (v & (f0 > 60) & (e > e.amax(1, keepdim=True) - 30)).float()
    hz = sr / nfft
    out = []
    for k in range(1, 5):
        def at(f):
            b = (f / hz).clamp(0, P.shape[1] - 2)
            b0 = b.floor().long()
            a = b - b0.float()
            return torch.gather(P, 1, b0[:, None]).squeeze(1) * (1 - a) + torch.gather(P, 1, (b0 + 1)[:, None]).squeeze(1) * a
        r = 10 * torch.log10(at(k * f0) / at((k + 0.5) * f0))
        out.append((r * m).sum(1) / m.sum(1).clamp(min=1) / 10)
    return torch.stack(out, 1)


class Critic(nn.Module):
    def __init__(self, n):
        super().__init__()
        self.net = nn.Sequential(nn.Linear(n, 32), nn.LeakyReLU(0.2), nn.Linear(32, 1))

    def forward(self, x):
        return self.net(x)[..., 0]


def pad_stack(xs, value=0):
    """list of [..., L_i] -> [N, ..., Lmax]"""
    L = max(x.shape[-1] for x in xs)
    return torch.stack([F.pad(x, (0, L - x.shape[-1]), value=value) for x in xs])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--dec', default=str(S / 'stage2_384x16_hn_relabel_h128_qat/step_010000.pt'))
    ap.add_argument('--disc', default=str(S / 'stage2_384x16_hn_relabel_h128_qat/latest.pt'), help='waveform discriminators to start from')
    ap.add_argument('--level', default=str(S / 'stage3_level_oracle/epoch_04.pt'))
    ap.add_argument('--lm', default=str(S / 'prosody_lm_level_hybrid_distill_all/best.pt'))
    ap.add_argument('--tune', default=str(S / 'tune_gru/best.pt'))
    ap.add_argument('--work', default=str(S / 'relabel_8x4'))
    ap.add_argument('--refined', default=str(S / 'f0_refined_relabel'))
    ap.add_argument('--max-train', type=int, default=0, help='use only this many training lines (0: all)')
    ap.add_argument('--steps', type=int, default=6000)
    ap.add_argument('--batch', type=int, default=8)
    ap.add_argument('--seg', type=int, default=96)
    ap.add_argument('--lr', type=float, default=2e-5, help='melody model and F0Net')
    ap.add_argument('--dec-lr', type=float, default=0.0, help='decoder + head (0: frozen)')
    ap.add_argument('--d-lr', type=float, default=2e-5)
    ap.add_argument('--mel-w', type=float, default=10.0)
    ap.add_argument('--fm-w', type=float, default=2.0)
    ap.add_argument('--gan-w', type=float, default=1.0)
    ap.add_argument('--crit-w', type=float, default=1.0)
    ap.add_argument('--moment-w', type=float, default=2.0)
    ap.add_argument('--anchor-w', type=float, default=0.5)
    ap.add_argument('--tau', type=float, nargs=2, default=(1.0, 0.3), help='Gumbel temperature, start and end')
    ap.add_argument('--val-every', type=int, default=1000)
    ap.add_argument('--init', help='a joint_ft step_*.pt to start the melody model and F0Net from (the anchor stays the original model)')
    ap.add_argument('--word-w', type=float, default=1.0, help='extra weight of the word-level and held-share moments (v1 overshot them)')
    args = ap.parse_args()
    dev = torch.device('cuda')
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    (out / 'config.json').write_text(json.dumps(vars(args), indent=1))
    torch.backends.cuda.matmul.allow_tf32 = torch.backends.cudnn.allow_tf32 = True

    phon, f0net, sproj, cb, code_dim = load_coded(args.level, dev)
    phon.requires_grad_(False); sproj.requires_grad_(False)
    f0net.train()
    lm = Melody(args.lm, cb, dev).lm
    lm.train()
    lm_ref = copy.deepcopy(lm).eval().requires_grad_(False)       # the anchor: the model the user liked
    if args.init:
        ic = torch.load(Path(args.init).expanduser(), map_location=dev, weights_only=False)
        lm.load_state_dict(ic['lm']); f0net.load_state_dict(ic['f0'])
        print(f"init from {args.init} (step {ic['step']})", flush=True)
    tune, tphon = load_tuner(args.tune, dev)
    tune.requires_grad_(False)
    tune.train()      # frozen, but cuDNN's GRU backward (gradients into the contour) needs train mode; no dropout in it
    ck = torch.load(Path(args.dec).expanduser(), map_location='cpu', weights_only=False)
    cfg = ck['config']; sr, hop = cfg['sr'], cfg['hop']
    dec = make_decoder(cfg).to(dev); dec.load_state_dict(ck['dec'])
    head = SpectralHead(ch=cfg['ch'], hn_sr=sr, up=cfg.get('head_up', 1)).to(dev); head.load_state_dict(ck['head'])
    train_dec = args.dec_lr > 0
    for m in (dec, head):
        m.train(train_dec); m.requires_grad_(train_dec)
    disc = Discriminators().to(dev)
    disc.load_state_dict(torch.load(Path(args.disc).expanduser(), map_location='cpu', weights_only=False)['disc'])
    crit = Critic(len(METRICS)).to(dev)
    mel = MelLoss(sr).to(dev)
    k = torch.arange(lm.n_codes, device=dev)
    word = (k >= FIRST).float()
    table = CODE_GAIN * torch.stack([((k - FIRST).float() * cb['bin'] - cb['range']) / 600 * word, word, (k == 0).float()], 1)
    brk = F.one_hot(torch.tensor(0, device=dev), lm.n_codes).float()

    # ---- the data, once: everything fixed per utterance, on the GPU ----
    work = Path(args.work); render = work / 'render'; refined = Path(args.refined)
    ok = lambda it: packed.exists(refined / f'{it.utt}.npy')
    train = [it for it in load_split(render, [work / 'manifests/presets_train.jsonl'], None, sr, hop) if int(it.frames.sum()) >= args.seg + 4 and ok(it)]
    if args.max_train:
        train = train[:args.max_train]
    val = [it for it in load_split(render, [work / 'manifests/presets_eval.jsonl'], None, sr, hop) if ok(it) and int(it.frames.sum()) >= args.seg + 4]
    val = sorted(val, key=lambda it: it.utt)[::max(1, len(val) // 24)][:24]
    print(f'train {len(train)} val {len(val)}: precomputing on the GPU', flush=True)
    style_cache = {}

    def style(it):
        key = it.style.tobytes()
        if key not in style_cache:
            st = torch.from_numpy(it.style).to(dev)[None]
            s_phon, s_frame = sproj(st)
            style_cache[key] = (st, s_phon, s_frame, sproj.films(st))
        return style_cache[key]

    def prep(it):
        st, s_phon, s_frame, films = style(it)
        tok = torch.from_numpy(it.tokens).long().to(dev)[None]
        feats, _ = phon(tok, torch.tensor([tok.shape[1]]), s_phon, films.get('dur'))
        fr = torch.from_numpy(it.frames).to(dev)
        T = int(it.frames.sum())
        segs = segments(it.tokens)
        e = np.r_[0, np.cumsum(it.frames)]
        rows = torch.stack([torch.cat([feats[0][:, a:b].mean(1), s_frame[0], torch.tensor([np.log(max(e[b] - e[a], 1)) / 3, float(w)], device=dev, dtype=torch.float32)])
                            for a, b, w in segs])
        isw = torch.tensor([w for _, _, w in segs], device=dev)
        tok_seg = np.concatenate([np.full(b - a, i) for i, (a, b, _) in enumerate(segs)])
        frame_seg = torch.from_numpy(np.repeat(tok_seg, it.frames)).to(dev)
        wid = -np.ones(len(segs), np.int64); wid[[i for i, (_, _, w) in enumerate(segs) if w]] = np.arange(sum(w for _, _, w in segs))
        word_id = torch.from_numpy(np.repeat(wid[tok_seg], it.frames)).to(dev)
        ref = lm_ref(rows[None], torch.full((1, len(segs)), lm.n_codes, dtype=torch.long, device=dev), [len(segs)])[0].argmax(-1)
        pos = position_channels(tok, fr[None], T)[0]
        f = packed.load(refined / f'{it.utt}.npy')
        f = np.pad(f, (0, max(0, T - len(f))))[:T]
        v = (f > 0) & (it.voiced[:T] > 0)
        t = np.arange(T)
        lf = np.interp(t, t[v], np.log(np.maximum(f, 1.0))[v]) if v.any() else np.full(T, 5.0)
        x = torch.from_numpy(np.stack([lf, np.where(v, 4.0, -4.0), np.zeros(T)]).astype(np.float32))[None].to(dev)
        lf_r = smooth_f0(x)[0, 0]
        v_r = torch.from_numpy(v).to(dev)
        w_audio = packed.read_wav(render / 'wav' / f'{it.utt}.wav')[1]
        return dict(it=it, tok=tok[0], feats=feats[0].half(), fr=fr, T=T, rows=rows, isw=isw, frame_seg=frame_seg, word_id=word_id,
                    n_words=int(isw.sum()), ref=ref, pos=pos.half(), lf_r=lf_r, v_r=v_r, audio=torch.from_numpy(w_audio.astype(np.int16)).to(dev),
                    st=st, s_frame=s_frame, films=films)

    with torch.no_grad():
        data = []
        for i, it in enumerate(train):
            data.append(prep(it))
            if i % 2000 == 0:
                print(f'  {i}/{len(train)}  GPU {torch.cuda.memory_allocated() / 2**30:.1f} GB', flush=True)
        vdata = [prep(it) for it in val]
        for d_ in data + vdata:      # the teacher's contour measures are fixed
            d_['m_real'] = contour_metrics(d_['lf_r'][None], d_['v_r'][None], d_['word_id'][None], max(d_['n_words'], 1))[0]
    print(f'precomputed; GPU {torch.cuda.memory_allocated() / 2**30:.1f} GB', flush=True)

    g_params = list(lm.parameters()) + list(f0net.parameters())
    groups = [{'params': g_params, 'lr': args.lr}]
    if train_dec:
        groups.append({'params': list(dec.parameters()) + list(head.parameters()), 'lr': args.dec_lr})
    opt_g = torch.optim.AdamW(groups, betas=(0.8, 0.99))
    opt_d = torch.optim.AdamW(list(disc.parameters()) + list(crit.parameters()), args.d_lr, betas=(0.8, 0.99))
    rng = np.random.default_rng(0)

    def generate(batch, tau, hard=True):
        """padded batch through the generator -> (f0e [N, 3, T], aligned [N, 192, T], mask [N, T], logits, voiced)"""
        N = len(batch)
        Smax = max(b['rows'].shape[0] for b in batch)
        rows = torch.stack([F.pad(b['rows'], (0, 0, 0, Smax - b['rows'].shape[0])) for b in batch])
        lens = [b['rows'].shape[0] for b in batch]
        lo = lm(rows, torch.full((N, Smax), lm.n_codes, dtype=torch.long, device=dev), lens)          # [N, S, codes]
        y = F.gumbel_softmax(lo, tau=tau, hard=True) if hard else F.one_hot(lo.argmax(-1), lm.n_codes).float()
        isw = torch.stack([F.pad(b['isw'], (0, Smax - len(b['isw']))) for b in batch])
        y = torch.where(isw[..., None], y, brk)
        ch_seg = y @ table                                                                              # [N, S, 3]
        Tm = max(b['T'] for b in batch)
        mask = torch.stack([torch.arange(Tm, device=dev) < b['T'] for b in batch])
        fseg = pad_stack([b['frame_seg'] for b in batch])
        ch = torch.gather(ch_seg, 1, fseg[..., None].expand(-1, -1, 3)).transpose(1, 2)                 # [N, 3, T]
        aligned = pad_stack([torch.repeat_interleave(b['feats'].float(), b['fr'], dim=-1) for b in batch])
        s_frame = torch.cat([b['s_frame'] for b in batch])
        pos = pad_stack([b['pos'].float() for b in batch])
        mf = mask[:, None].float()
        x = torch.cat([aligned, style_channels(s_frame, Tm), pos, ch], 1) * mf
        films = [tuple(torch.cat([b['films']['f0'][i][j] for b in batch]) for j in range(len(batch[0]['films']['f0'][i])))
                 for i in range(len(batch[0]['films']['f0']))]
        raw = f0net(x, films)
        f0e, v = f0e_batch(raw, mask)
        tf = pad_stack([torch.repeat_interleave(b['tok'], b['fr']) for b in batch])
        f0e = tune.tune(tf, f0e, aligned if tphon else None)
        return f0e, aligned, mask, lo, v

    def crops(batch, f0e, aligned, seg):
        L = (seg - 1) * hop
        starts = [int(rng.integers(b['T'] - seg + 1)) for b in batch]
        x = torch.stack([aligned[i, :, s:s + seg] for i, s in enumerate(starts)])
        f = torch.stack([f0e[i, :, s:s + seg] for i, s in enumerate(starts)])
        ys = []
        for b, s in zip(batch, starts):
            a0 = s * hop + hop // 2
            w = b['audio'][a0:a0 + L].float() / 32768.0
            ys.append(F.pad(w, (0, L - w.shape[0])))
        return x, f, torch.stack(ys)[:, None], starts

    def step_metrics(batch, f0e, v, mask, y_hat, y, starts, seg):
        Tm = f0e.shape[-1]
        word_id = pad_stack([b['word_id'] for b in batch], value=-1)
        nw = max(max(b['n_words'] for b in batch), 1)
        m_fake = contour_metrics(f0e[:, 0], v, word_id, nw)
        m_real = torch.stack([b['m_real'] for b in batch])
        sl = lambda t, i, s: t[i, s:s + seg]
        f_f = torch.stack([torch.exp(sl(f0e[:, 0], i, s)) for i, s in enumerate(starts)])
        v_f = torch.stack([sl(v, i, s) for i, s in enumerate(starts)])
        f_r = torch.stack([torch.exp(b['lf_r'][s:s + seg]) for b, s in zip(batch, starts)])
        v_r = torch.stack([b['v_r'][s:s + seg] for b, s in zip(batch, starts)])
        mf = torch.cat([m_fake, harm_valley(y_hat[:, 0], f_f, v_f, sr, hop)], 1)
        mr = torch.cat([m_real, harm_valley(y[:, 0], f_r, v_r, sr, hop)], 1)
        return mf, mr.detach()

    log = open(out / 'log.jsonl', 'a')
    mom_w = torch.tensor([args.word_w if m in ('held', 'word_spread', 'word_step') else 1.0 for m in METRICS], device=dev)
    mu = sd = None
    acc, nacc, t0 = None, 0, time.time()
    names = ['mel', 'g', 'fm', 'crit_g', 'moment', 'anchor', 'd', 'crit_d']

    def validate(step):
        lm.eval(); f0net.eval(); dec.eval(); head.eval()
        sd_dir = out / 'samples' / f'step_{step:06d}'; sd_dir.mkdir(parents=True, exist_ok=True)
        rf, rr, changed, words = [], [], 0, 0
        with torch.no_grad():
            for i in range(0, len(vdata), 8):
                batch = vdata[i:i + 8]
                f0e, aligned, mask, lo, v = generate(batch, 1.0, hard=False)
                for j, b in enumerate(batch):
                    T = b['T']
                    if i + j < 6:
                        y = synth(dec, head, aligned[j:j + 1, :, :T], f0e[j:j + 1, :, :T], hop, (T - 1) * hop, b['st'])[0]
                        wavfile.write(sd_dir / f"{b['it'].utt}.wav", sr, (y.clamp(-1, 1).cpu().numpy() * 32767).astype(np.int16))
                    S_ = b['rows'].shape[0]
                    pick = lo[j, :S_].argmax(-1)
                    changed += int(((pick != b['ref']) & b['isw']).sum()); words += int(b['isw'].sum())
                word_id = pad_stack([b['word_id'] for b in batch], value=-1)
                nw = max(max(b['n_words'] for b in batch), 1)
                rf.append(contour_metrics(f0e[:, 0], v, word_id, nw).cpu()); rr.append(torch.stack([b['m_real'] for b in batch]).cpu())
        rf, rr = torch.cat(rf), torch.cat(rr)
        card = {m: {'student': round(float(rf[:, i].mean()), 4), 'teacher': round(float(rr[:, i].mean()), 4)} for i, m in enumerate(CONTOUR)}
        crit_w = crit.net[0].weight.detach().abs().sum(0).cpu().numpy()
        rec = {'step': step, 'val': True, 'words_changed_vs_start': round(changed / max(words, 1), 4), 'card': card,
               'critic_attention': {m: round(float(w), 3) for m, w in zip(METRICS, crit_w / crit_w.sum())}}
        print(json.dumps(rec), flush=True); log.write(json.dumps(rec) + '\n'); log.flush()
        state = {'lm': lm.state_dict(), 'f0': f0net.state_dict(), 'step': step, 'config': vars(args)}
        if train_dec:
            state['dec'], state['head'] = dec.state_dict(), head.state_dict()
        torch.save(state, out / f'step_{step:06d}.pt')
        lm.train(); f0net.train(); dec.train(train_dec); head.train(train_dec)

    validate(0)
    for step in range(1, args.steps + 1):
        tau = args.tau[0] * (args.tau[1] / args.tau[0]) ** min(1.0, step / (0.5 * args.steps))
        batch = [data[i] for i in rng.integers(len(data), size=args.batch)]
        f0e, aligned, mask, lo, v = generate(batch, tau)
        x, f, y, starts = crops(batch, f0e, aligned, args.seg)
        st = torch.cat([b['st'] for b in batch])
        y_hat = synth(dec, head, x, f, hop, (args.seg - 1) * hop, st)[:, None]
        mf, mr = step_metrics(batch, f0e, v, mask, y_hat, y, starts, args.seg)
        mu = mr.mean(0) if mu is None else 0.99 * mu + 0.01 * mr.mean(0)
        sd = mr.std(0) + 1e-3 if sd is None else 0.99 * sd + 0.01 * (mr.std(0) + 1e-3)
        # discriminators: waveform and metric critic
        opt_d.zero_grad(set_to_none=True)
        ld = d_loss(disc(y), disc(y_hat.detach()))
        lc = ((1 - crit(mr)) ** 2).mean() + (crit(mf.detach()) ** 2).mean()
        (ld + lc).backward()
        opt_d.step()
        # generator
        real, fake = disc(y), disc(y_hat)
        lmel = mel(y_hat.squeeze(1), y.squeeze(1))
        lg, lfm = g_loss(fake), fm_loss(real, fake)
        lcg = ((1 - crit(mf)) ** 2).mean()
        lmom = ((((mf.mean(0) - mu) / sd).abs() + ((mf.std(0) - sd) / sd).abs()) * mom_w).sum() / mom_w.sum()
        Smax = lo.shape[1]
        isw = torch.stack([F.pad(b['isw'], (0, Smax - len(b['isw']))) for b in batch])
        ref = torch.stack([F.pad(b['ref'], (0, Smax - len(b['ref']))) for b in batch])
        lan = F.cross_entropy(lo[isw], ref[isw])
        loss = args.mel_w * lmel + args.gan_w * lg + args.fm_w * lfm + args.crit_w * lcg + args.moment_w * lmom + args.anchor_w * lan
        opt_g.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(g_params, 5.0)
        opt_g.step()
        vals = torch.stack([lmel, lg, lfm, lcg, lmom, lan, ld, lc]).detach()
        acc = vals if acc is None else acc + vals
        nacc += 1
        if step % 100 == 0:
            a = (acc / nacc).tolist()
            rec = {'step': step, 'sec': round(time.time() - t0, 1), 'tau': round(tau, 3), **{n_: round(v_, 4) for n_, v_ in zip(names, a)}}
            print(rec, flush=True); log.write(json.dumps(rec) + '\n'); log.flush()
            acc, nacc, t0 = None, 0, time.time()
        if step % args.val_every == 0 or step == args.steps:
            validate(step)


if __name__ == '__main__':
    main()
