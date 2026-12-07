"""Stage 3a: fine-tune F0Net against a per-feature swap discriminator (docs/HANDOFF-student.md, session 4).

    python -m tools.student.train_swapd --out work/student/stage3_swapd \
        --init work/student/stage1_presets_pos/best.pt

The discriminator sees the decoder's input contours (log-F0, voicing, energy; prepared and smoothed the way
the decoder gets them) in which each channel is independently a patchwork of teacher and student segments, and
predicts per channel and per frame which is the student's. F0Net is trained to make its segments pass as the
teacher's, on top of the stage-1 L1 losses. Unlike stage 1's whole-contour GAN (wiggly), the judgement is local
and per feature: "this energy dip doesn't fit the phonemes and the pitch around it". PhonemeNet and StyleProj
stay frozen (the stage-2 decoder was trained on their features). Teacher durations throughout (teacher forcing);
the swap is therefore at the teacher's timing. Saves a stage-1-format checkpoint per epoch.
"""
import argparse
import copy
import json
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from tools.student.adv import LF0_MEAN, LF0_STD
from tools.student.data import Stats, batches, collate, load_split, use_preset_centroids
from tools.student.model import POS_CH, STYLE_CH, F0Net, PhonemeNet, StyleProj, enable_qat_f0, position_channels, smooth_f0, style_channels
from tools.student.notes import C2, NoteTargets, TapHead, apply_taps, note_loss, spread_loss
from tools.student.train_predictors import evaluate, regulate, shape_loss, masks
from tools.student import packed

CH = ('pitch', 'voicing', 'energy')
CODE_GAIN = 10.0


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


def decoder_contours(lf0, vlogit, en, voiced, fm, hard_soft=True, lf_smoothed=None):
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
    p = x[:, 0] if lf_smoothed is None else lf_smoothed          # learned taps / note_smooth replace the Hann
    x = torch.stack([(p - LF0_MEAN) / LF0_STD, x[:, 1] / 4, x[:, 2]], 1)
    return x * fm[:, None]


def swap_masks_np(N, T, rng, p_all=0.25, seg=(6, 48)):
    """[N, 3, T] 0/1: 1 where the student's channel is used. Per sample and channel: all student (p_all), else
    alternating segments of random length."""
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
    return m


def crossfade(m, fm):
    """3-frame crossfades at the seams, padding masked"""
    m = F.avg_pool1d(F.pad(m, (1, 1), mode='replicate'), 3, 1)
    return m * fm[:, None]


def swap_masks(N, T, fm, rng, device, **kw):
    return crossfade(torch.from_numpy(swap_masks_np(N, T, rng, **kw)).to(device), fm)


def utterance_styles(train, val, source, phon, sproj, device, work):
    """utt -> [256] style for F0Net: the clip's own teacher style, or the preset centre's acoustic half + its training
    mean prosodic half + a ridge prediction (from the line's mean phoneme-encoder features and preset) of the line's
    within-preset prosodic deviation. Held-out R2 of that prediction ~0.75 (top components 0.96, 0.91)."""
    from sklearn.linear_model import Ridge
    clip = {}
    for it in train + val:
        z = packed.load(work / 'render' / 'feat' / f'{it.utt}.npz')
        clip[it.utt] = np.r_[z['style_ref'], z['style_s']].astype(np.float32)
    if source == 'clip':
        return clip
    pre = {it.utt: int(it.utt.rsplit('_p', 1)[1]) for it in train + val}
    feats = {}
    with torch.no_grad():
        for it in train + val:
            tok = torch.from_numpy(it.tokens).long()[None].to(device)
            st = torch.from_numpy(it.style)[None].to(device)
            s_phon, _ = sproj(st)
            f, _ = phon(tok, torch.tensor([tok.shape[1]]), s_phon, sproj.films(st).get('dur'))
            feats[it.utt] = f[0].mean(1).cpu().numpy()
    mean_s = {p: np.mean([clip[it.utt][128:] for it in train if pre[it.utt] == p], 0) for p in set(pre.values())}
    X = lambda u: np.r_[feats[u], np.eye(5)[pre[u]]]
    tr = [it.utt for it in train]
    r = Ridge(alpha=1.0).fit(np.stack([X(u) for u in tr]), np.stack([clip[u][128:] - mean_s[pre[u]] for u in tr]))
    out = {}
    for it in train + val:
        u = it.utt
        dev = r.predict(X(u)[None])[0]
        out[u] = np.r_[it.style[:128], mean_s[pre[u]] + dev].astype(np.float32)
    va = [it.utt for it in val]
    err = np.mean([np.sum((out[u][128:] - clip[u][128:]) ** 2) for u in va])
    tot = np.mean([np.sum((clip[u][128:] - mean_s[pre[u]]) ** 2) for u in va])
    print(f'predicted line styles: held-out R2 of the prosodic deviation {1 - err / tot:.2f}', flush=True)
    return out


def word_pattern(it, lf, teacher_words):
    """Sentence pattern of word levels (eval_f0_words): correlation with the teacher's, direction agreement of
    word-to-word moves (25-cent dead band), offset-removed error (cents), move spread."""
    from tools.student.eval_f0_words import word_stats
    if it.utt not in teacher_words:
        teacher_words[it.utt] = word_stats(it, it.log_f0)[0]
    a, b = teacher_words[it.utt], word_stats(it, lf)[0]
    ok = ~np.isnan(a) & ~np.isnan(b)
    if ok.sum() < 3:
        return None
    a, b = a[ok], b[ok]
    da, db = np.diff(a), np.diff(b)
    sg = lambda d: np.where(d > 25, 1, np.where(d < -25, -1, 0))
    c = np.corrcoef(a, b)[0, 1] if a.std() > 0 and b.std() > 0 else np.nan
    return c, np.mean(sg(da) == sg(db)), np.mean(np.abs((b - b.mean()) - (a - a.mean()))), db.std() / max(da.std(), 1)


def frame_codes(items, codes, T, fill=0):
    """[N, T] per-frame prosody code (prosody_codes.py token codes repeated over each token's frames)"""
    out = torch.full((len(items), T), fill, dtype=torch.long)
    for i, it in enumerate(items):
        c = np.repeat(codes[it.utt], it.frames)
        out[i, :len(c)] = torch.from_numpy(c[:T])
    return out


def token_moves(pred, it):
    """Per-token median log-F0 on teacher-voiced frames, offset removed: mean |interval error| (cents) and the
    student's/teacher's interval spread. The teacher vs its own 0.9x/1.1x renders: ~47 cents, 1.0."""
    e = np.r_[0, np.cumsum(it.frames)]
    v = it.voiced > 0
    a, b = [], []
    for s, t in zip(e[:-1], e[1:]):
        m = v[s:t]
        if m.sum() >= 2:
            a.append(np.median(it.log_f0[s:t][m])); b.append(np.median(pred[s:t][m]))
    if len(a) < 4:
        return None
    da, db = np.diff(np.array(a)), np.diff(np.array(b))
    return np.abs(da - db).mean() * C2, db.std() / max(da.std(), 1e-6)


class Batches(torch.utils.data.Dataset):
    """Prepared training batches for DataLoader workers (the GPU step is milliseconds for this small net;
    single-threaded collation, swap masks and note targets were the bottleneck): one length-bucketed batch per
    index, with the swap mask and (optionally) the note targets."""

    def __init__(self, items, stats, batch_frames, notes, want_notes, seed, codes=None, shapes=None, style_utt=None):
        self.items, self.stats, self.notes, self.want, self.seed, self.codes = items, stats, notes, want_notes, seed, codes
        self.shapes, self.style_utt = shapes, style_utt
        self.idx = batches(items, batch_frames, False, np.random.default_rng(0))
        self.epoch = 0

    def __len__(self):
        return len(self.idx)

    def __getitem__(self, k):
        its = [self.items[i] for i in self.idx[k]]
        b = collate(its, self.stats)
        T = b['log_f0'].shape[1]
        rng = np.random.default_rng((self.seed, k, torch.utils.data.get_worker_info().seed % 2 ** 32 if torch.utils.data.get_worker_info() else 0))
        b['swap'] = torch.from_numpy(swap_masks_np(len(its), T, rng))
        if self.want:
            b['note_tgt'], b['note_sid'], b['note_lv'], b['note_pairs'] = self.notes.batch(its, T, 'cpu')
        if self.codes is not None:
            b['codes'] = frame_codes(its, self.codes, T)
        if self.shapes is not None:
            b['shapes'] = frame_codes(its, self.shapes, T, -1)
        if self.style_utt is not None:
            b['style_utt'] = torch.from_numpy(np.stack([self.style_utt[it.utt] for it in its]))
        return b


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
    ap.add_argument('--taps', type=int, default=0, help='learned per-frame smoothing kernel (notes.TapHead), K taps; 0 = smooth_f0 Hann')
    ap.add_argument('--note', type=float, default=0.0, help='note-level loss weight (teacher plateau means + intervals, notes.note_loss)')
    ap.add_argument('--spread', type=float, default=0.0, help='move-size loss weight (notes.spread_loss)')
    ap.add_argument('--workers', type=int, default=6, help='DataLoader workers preparing batches')
    ap.add_argument('--codes', help='prosody_codes .pkl: condition F0Net on per-word contour codes (teacher codes in training)')
    ap.add_argument('--code-dim', type=int, default=16, help='code embedding channels into F0Net')
    ap.add_argument('--style-source', choices=['preset', 'clip', 'pred'], default='preset',
                    help="style into F0Net's FiLM / style channels: the preset centre (as before), the clip's own teacher "
                         "style (upper bound; not available at runtime) or a ridge prediction of the line's within-preset "
                         "deviation from its averaged phoneme-encoder features. The encoder (and so the decoder's input) "
                         "keeps the preset centre either way.")
    ap.add_argument('--qat', action='store_true', help='KPU-style uint8 fake quantization in F0Net (enable_qat_f0)')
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
    codes, code_dim, shapes, n_shapes = None, 0, None, 0
    if args.codes:
        import pickle
        from tools.student.prosody_codes import FIRST
        cb = pickle.load(open(Path(args.codes).expanduser(), 'rb'))
        codes = cb['token_codes']
        n0 = len(train), len(val)
        train, val = [it for it in train if it.utt in codes], [it for it in val if it.utt in codes]  # the corpus has grown since the codebook
        print(f'codes for {len(train)} / {n0[0]} train, {len(val)} / {n0[1]} val', flush=True)
        shapes, n_shapes = (cb['token_shapes'], cb['n_shapes']) if cb.get('mode') == 'level_shape' else (None, 0)
        if cb.get('mode') in ('level', 'level_shape'):   # word base level as a number (+ voiced-word, break flags)
            code_dim, code_emb = 3 + n_shapes, None      # + one-hot word shape (shape_codes.py)
            lv_bin, lv_range = cb['bin'], cb['range']
        else:
            code_dim = args.code_dim
            code_emb = nn.Embedding(FIRST + cb['k'], code_dim).to(device)
            nn.init.normal_(code_emb.weight, std=1.0)

    def code_channels(c, shp=None):
        if code_emb is not None:
            return code_emb(c).transpose(1, 2)
        if n_shapes:
            oh = F.one_hot(shp.clamp(min=0), n_shapes).float() * (shp >= 0).float()[..., None]
            word = (c >= FIRST).float()
            lvl = ((c - FIRST).float() * lv_bin - lv_range) / 600 * word
            return CODE_GAIN * torch.cat([torch.stack([lvl, word, (c == 0).float()], 1), oh.transpose(1, 2)], 1)
        word = (c >= FIRST).float()
        lvl = ((c - FIRST).float() * lv_bin - lv_range) / 600 * word
        # x CODE_GAIN: these channels' input weights start at zero in a low-LR fine-tune; under Adam a k-times
        # larger input is a k-times faster weight (at gain 1 the oracle levels were still unused after an epoch)
        return CODE_GAIN * torch.stack([lvl, word, (c == 0).float()], 1)
    f0net = F0Net(block=c1['block'], style_ch=STYLE_CH, dropout=c1.get('dropout', 0.0),
                  pos_ch=(POS_CH if c1.get('pos') else 0) + code_dim).to(device)
    film = dict(film_f0=(len(f0net.blocks), f0net.inp.out_channels), film_dur=(len(phon.dur), phon.dur_in.out_channels)) if c1.get('film') else {}
    sproj = StyleProj(**film).to(device)
    w = ck['f0']['inp.weight']
    if w.shape[1] < f0net.inp.in_channels:       # code channels start at zero weight: the run starts at stage 1
        ck['f0']['inp.weight'] = torch.cat([w, w.new_zeros(w.shape[0], f0net.inp.in_channels - w.shape[1], w.shape[2])], 1)
    phon.load_state_dict(ck['phoneme']); f0net.load_state_dict(ck['f0']); sproj.load_state_dict(ck['style_proj'])
    if args.qat:
        enable_qat_f0(f0net).to(device)
    phon.eval(); sproj.eval()
    for p in list(phon.parameters()) + list(sproj.parameters()):
        p.requires_grad_(False)
    d = SwapD(f0net.inp.in_channels, ch=args.d_ch).to(device)
    taps = TapHead(f0net.inp.out_channels, args.taps).to(device) if args.taps else None
    style_utt, sproj_f0 = None, None
    if args.style_source != 'preset':
        style_utt = utterance_styles(train, val, args.style_source, phon, sproj, device, work)
        sproj_f0 = copy.deepcopy(sproj).train()          # trainable copy: FiLM for F0Net from per-line styles
        for p_ in sproj_f0.parameters():
            p_.requires_grad_(True)
    g_params = list(f0net.parameters()) + (list(taps.parameters()) if taps else []) + (list(code_emb.parameters()) if codes is not None and code_emb is not None else [])
    g_params += list(sproj_f0.parameters()) if sproj_f0 is not None else []
    opt = torch.optim.AdamW(g_params, lr=args.lr, weight_decay=c1.get('wd', 1e-4))
    notes = NoteTargets()
    d_opt = torch.optim.AdamW(d.parameters(), lr=args.d_lr, betas=(0.5, 0.9), weight_decay=1e-4)
    chw = torch.tensor([float(x) for x in args.ch_w.split(',')], device=device)[None, :, None]
    rng = np.random.default_rng(0)
    cfg = {**c1, 'out': str(out), 'stage3': {**vars(args)}, 'code_dim': code_dim, 'codes': args.codes}
    (out / 'config.json').write_text(json.dumps(cfg, indent=1))
    log = open(out / 'log.jsonl', 'a')

    def forward(b):
        tm, fm = masks(b, device)
        with torch.no_grad():
            s_phon, s_frame = sproj(b['style'])
            films = sproj.films(b['style'])
        if sproj_f0 is not None:                         # per-line style for F0Net only
            _, s_frame = sproj_f0(b['style_utt'])
            films = {**films, 'f0': sproj_f0.films(b['style_utt']).get('f0')}
        with torch.no_grad():
            feats, _ = phon(b['tokens'], b['tok_len'], s_phon, films.get('dur'))
            x = regulate(feats, b['frames'], b['frame_len'])
        x = torch.cat([x, style_channels(s_frame, x.shape[-1])], 1)     # outside no_grad: per-line style trains
        if f0net.inp.in_channels == x.shape[1] + POS_CH + code_dim:
            x = torch.cat([x, position_channels(b['tokens'], b['frames'], x.shape[-1])], 1)
        if codes is not None:
            x = torch.cat([x, code_channels(b['codes'], b.get('shapes'))], 1)
        o, h = f0net(x, films.get('f0'), hidden=True)
        lf_s = apply_taps(interp_unvoiced(o[:, 0], b['voiced'], fm), taps(h)) if taps else None
        return x, fm, o, lf_s

    def swap_batch(b, x, fm, o, lf_s=None, tgt=None, m=None):
        stu = decoder_contours(o[:, 0], o[:, 1], o[:, 2], b['voiced'], fm, lf_smoothed=lf_s)
        tea = decoder_contours(b['log_f0'], torch.where(b['voiced'] > 0.5, 4.0, -4.0), b['energy'], b['voiced'], fm, False,
                               lf_smoothed=tgt if lf_s is not None else None)
        m = swap_masks(x.shape[0], x.shape[-1], fm, rng, device) if m is None else crossfade(m, fm)
        return stu, tea, m

    def d_stats(logit, m, fm):
        hard = (m > 0.5).float()
        acc = (((logit > 0).float() == hard).float() * fm[:, None]).sum((0, 2)) / fm.sum()
        return acc

    want_notes = bool(taps or args.note or args.spread)
    if want_notes:                 # fill the cache before the workers fork (they inherit it)
        t1 = time.time()
        for it in train + val:
            notes(it)
        print(f'note targets in {time.time() - t1:.0f} s', flush=True)
    loader = torch.utils.data.DataLoader(Batches(train, stats, args.batch_frames, notes, want_notes, 0, codes, shapes, style_utt), batch_size=None,
                                         shuffle=True, num_workers=args.workers, persistent_workers=True, prefetch_factor=4)
    step_n = 0
    teacher_words = {}
    for epoch in range(1, args.epochs + 1):
        te, tot, nb = time.time(), {}, 0
        f0net.train()
        for b in loader:
            b = {k: v.to(device, non_blocking=True) for k, v in b.items()}
            x, fm, o, lf_s = forward(b)
            lf0, vlogit, en = o[:, 0], o[:, 1], o[:, 2]
            vm = b['voiced'] * fm
            tgt, sid, lv, pairs = (b['note_tgt'], b['note_sid'], b['note_lv'], b['note_pairs']) if want_notes else (None,) * 4
            if taps:      # the smoothed output is what the decoder gets: fit it to the note_smoothed teacher
                rec = ((lf_s - tgt).abs() * vm).sum() / vm.sum().clamp(min=1) + 3.0 * shape_loss(lf_s, tgt, vm) \
                    + 0.2 * ((lf0 - b['log_f0']).abs() * vm).sum() / vm.sum().clamp(min=1)
            else:
                rec = ((lf0 - b['log_f0']).abs() * vm).sum() / vm.sum().clamp(min=1) + 3.0 * shape_loss(lf0, b['log_f0'], vm)
            rec = rec + ((en - b['energy']).abs() * fm).sum() / fm.sum()
            if args.note:
                nl, ni = note_loss(lf_s if taps else lf0, sid, lv, pairs)
                rec = rec + args.note * (nl + ni)
            if args.spread:
                rec = rec + args.spread * spread_loss(lf_s if taps else lf0, tgt, vm)
            vloss = (F.binary_cross_entropy_with_logits(vlogit, b['voiced'], reduction='none') * fm).sum() / fm.sum()
            stu, tea, m = swap_batch(b, x, fm, o, lf_s, tgt, b['swap'])
            mix = m * stu + (1 - m) * tea
            mask = fm[:, None]
            # discriminator: which frames of each channel are the student's
            xd = x.detach()                     # x carries gradient through per-line style channels; D must not
            dl_ = d(mix.detach(), xd, mask)
            dl = (F.binary_cross_entropy_with_logits(dl_, m, reduction='none') * mask).sum() / (3 * fm.sum())
            d_opt.zero_grad(set_to_none=True); dl.backward(); d_opt.step()
            # generator: the student's frames should read as the teacher's
            loss = args.rec * rec + vloss
            if step_n >= args.d_warmup and args.adv > 0:
                gl_ = d(mix, xd, mask)
                g = (F.binary_cross_entropy_with_logits(gl_, torch.zeros_like(gl_), reduction='none') * m * chw).sum() / m.sum().clamp(min=1)
                loss = loss + args.adv * g
            else:
                g = torch.zeros(())
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(g_params, 1.0)
            opt.step()
            acc = d_stats(dl_.detach(), m, fm)
            for k, v in {'rec': rec.item(), 'voicing': vloss.item(), 'd': dl.item(), 'g': float(g),
                         **{f'dacc_{c}': acc[i].item() for i, c in enumerate(CH)}}.items():
                tot[k] = tot.get(k, 0) + v
            nb += 1; step_n += 1
            if step_n % 200 == 0:
                print(f'  step {step_n}: ' + ' '.join(f'{k} {v / nb:.3f}' for k, v in tot.items()), flush=True)
        # validation: stage-1 metrics + discriminator accuracy on all-student vs teacher contours
        if codes is None:
            v = evaluate(phon, f0net, val, stats, device, args.batch_frames, sproj)
        else:                          # evaluate() has no code input; token_moves below is the measure
            v = {k: float('nan') for k in ('f0_rmse_cents', 'voicing_acc', 'energy_mae', 'f0_spread_ratio', 'en_spread_ratio')}
        phon.eval(); f0net.eval()     # evaluate() leaves both in train mode
        if taps: taps.eval()
        vacc, vn, vnote, tmv, wpat = torch.zeros(3, device=device), 0, np.zeros(2), [], []
        with torch.no_grad():
            for idx in batches(val, args.batch_frames, False, np.random.default_rng(1)):
                its = [val[i] for i in idx]
                b = collate(its, stats)
                if codes is not None:
                    b['codes'] = frame_codes(its, codes, b['log_f0'].shape[1])
                if shapes is not None:
                    b['shapes'] = frame_codes(its, shapes, b['log_f0'].shape[1], -1)
                if style_utt is not None:
                    b['style_utt'] = torch.from_numpy(np.stack([style_utt[it.utt] for it in its]))
                b = {k: v_.to(device) for k, v_ in b.items()}
                x, fm, o, lf_s = forward(b)
                tgt, sid, lv, pairs = notes.batch(its, x.shape[-1], device)
                stu, tea, m = swap_batch(b, x, fm, o, lf_s, tgt)
                lo = d(m * stu + (1 - m) * tea, x, fm[:, None])
                vacc += d_stats(lo, m, fm) * len(idx); vn += len(idx)
                # note-level error of what the decoder gets (taps, or smooth_f0's Hann without them), in cents
                pf = lf_s if taps else smooth_f0(torch.stack([interp_unvoiced(o[:, 0], b['voiced'], fm), o[:, 1], o[:, 2]], 1))[:, 0]
                vnote += np.array([t.item() for t in note_loss(pf, sid, lv, pairs)]) * C2 * len(idx)
                pn = pf.cpu().numpy()
                tmv += [r for r in (token_moves(pn[i], it) for i, it in enumerate(its)) if r is not None]
                for i, it in enumerate(its):
                    r = word_pattern(it, pn[i, :len(it.voiced)], teacher_words)
                    if r is not None:
                        wpat.append(r)
        vacc = (vacc / vn).tolist(); vnote = (vnote / vn).tolist(); tmv = np.mean(tmv, 0).tolist()
        wp = np.nanmean(np.array(wpat), 0).tolist()
        if taps: taps.train()
        rec_ = {'epoch': epoch, 'sec': round(time.time() - te, 1), 'train': {k: round(x / nb, 4) for k, x in tot.items()},
                'val': {**{k: round(x, 4) for k, x in v.items()}, **{f'dacc_{c}': round(a, 4) for c, a in zip(CH, vacc)},
                        'note_level_cents': round(vnote[0], 1), 'note_interval_cents': round(vnote[1], 1),
                        'token_interval_cents': round(tmv[0], 1), 'token_move_size': round(tmv[1], 3),
                        'word_corr': round(wp[0], 3), 'word_direction': round(wp[1], 3), 'word_offset_err': round(wp[2], 1),
                        'word_move_spread': round(wp[3], 3)}}
        log.write(json.dumps(rec_) + '\n'); log.flush()
        print(f"epoch {epoch}: f0 {v['f0_rmse_cents']:.0f}c voicing {v['voicing_acc']:.3f} energy {v['energy_mae']:.3f} "
              f"spread f0 {v['f0_spread_ratio']:.2f} en {v['en_spread_ratio']:.2f} | val D acc "
              + ' '.join(f'{c} {a:.3f}' for c, a in zip(CH, vacc))
              + f" | notes: level {vnote[0]:.1f}c interval {vnote[1]:.1f}c | token moves {tmv[0]:.0f}c size {tmv[1]:.2f}"
              + f" | words: corr {wp[0]:.2f} dir {wp[1]:.2f} offset {wp[2]:.0f}c spread {wp[3]:.2f} ({rec_['sec']} s)", flush=True)
        torch.save({'phoneme': phon.state_dict(), 'f0': f0net.state_dict(), 'style_proj': sproj.state_dict(),
                    'style_proj_f0': sproj_f0.state_dict() if sproj_f0 is not None else None,
                    'config': cfg, 'epoch': epoch, 'val': rec_['val'], 'swapd': d.state_dict(),
                    'taps': taps.state_dict() if taps else None,
                    'code_emb': code_emb.state_dict() if codes is not None and code_emb is not None else None}, out / f'epoch_{epoch:02d}.pt')


if __name__ == '__main__':
    main()
