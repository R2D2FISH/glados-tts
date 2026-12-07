"""Stage 2: DecoderNet + SpectralHead on teacher features (docs/SPEC.md, Training stages).

    python -m tools.student.train_decoder --out work/student/stage2 \
        --stage1 work/student/stage1_presets_pos/best.pt

Teacher forcing: the frozen stage-1 PhonemeNet (preset style) gives encoder features, length-regulated
by the TEACHER durations; F0 / voicing / energy are the teacher's (unvoiced log-F0 interpolated across
the gap, voicing as a +-4 logit, energy standardized), through smooth_f0 as at runtime. The decoder
predicts log-magnitude + phase pairs, iSTFT makes audio. Losses: multi-resolution mel L1, then (after
--gan-start steps) least-squares GAN with multi-period + multi-resolution discriminators and feature
matching. Trains on random crops; validation renders whole eval utterances to <out>/samples.
"""
import argparse
import copy
import json
import math
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F
from scipy.io import wavfile

from tools.student.data import Stats, load_split, use_preset_centroids
from tools.student.disc import Discriminators, MelLoss, d_loss, fm_loss, g_loss
from tools.student.model import MICRO_MAX, POS_CH, PhonemeNet, SpectralHead, StyleProj, hn_glue, make_decoder, istft_glue, position_channels, smooth_f0, style_channels, upsample_frames
from tools.student.k210_f0net import load as load_stage1
from tools.student import packed
from tools.paths import CACHE, fix


def load_audio(items, render: Path, sr: int, cache: Path):
    """utt -> int16 waveform at `sr`, cached in one .npy (+ offsets json) so restarts skip the HDD scan."""
    idx_path = cache.with_suffix('.json')
    if cache.exists() and idx_path.exists():
        idx = json.loads(idx_path.read_text())
        if all(it.utt in idx for it in items):
            data = np.load(cache, mmap_mode='r')
            return {u: data[a:b] for u, (a, b) in idx.items()}
    import torchaudio.functional as AF
    chunks, idx, pos = [], {}, 0
    for i, it in enumerate(items):
        file_sr, w = packed.read_wav(render / 'wav' / f'{it.utt}.wav')
        if file_sr != sr:
            w = (AF.resample(torch.from_numpy(w.astype(np.float32)), file_sr, sr).clamp(-32768, 32767)).short().numpy()
        chunks.append(w.astype(np.int16))
        idx[it.utt] = (pos, pos + len(w))
        pos += len(w)
        if i % 2000 == 0:
            print(f'audio {i}/{len(items)}', flush=True)
    data = np.concatenate(chunks)
    cache.parent.mkdir(parents=True, exist_ok=True)
    np.save(cache, data)
    idx_path.write_text(json.dumps(idx))
    return {u: data[a:b] for u, (a, b) in idx.items()}


def teacher_f0e(it, stats, refined_dir=None) -> torch.Tensor:
    """[3, T]: log-F0 (unvoiced gaps interpolated), voicing logit, standardized energy; smoothed.
    refined_dir (refine_f0.py): log-F0 from the teacher's F0 refined on its own wav, unsmoothed, so the HN head's
    harmonic source lines up with the target's harmonics (voicing and energy are smoothed as before)."""
    v = it.voiced > 0
    t = np.arange(len(v))
    lf = it.log_f0
    if refined_dir is not None:
        f = packed.load(Path(fix(refined_dir)).expanduser() / f'{it.utt}.npy')
        f = np.pad(f, (0, max(0, len(v) - len(f))))[:len(v)]
        lf = np.where(v & (f > 0), np.log(np.maximum(f, 1.0)), lf)
    lf0 = np.interp(t, t[v], lf[v]) if v.any() else np.full(len(v), 5.0)
    x = np.stack([lf0, np.where(v, 4.0, -4.0), (it.energy - stats.e_mean) / stats.e_std]).astype(np.float32)
    y = smooth_f0(torch.from_numpy(x)[None])[0]
    if refined_dir is not None:
        y[0] = torch.from_numpy(x[0])
    return y


class Encoder:
    """Frozen stage-1 PhonemeNet with the preset style: tokens -> aligned features at teacher durations."""

    def __init__(self, phon, sproj, device):
        self.phon, self.sproj, self.device = phon.to(device), sproj.to(device), device

    def __call__(self, items):
        with torch.set_grad_enabled(getattr(self, 'trainable', False) and torch.is_grad_enabled()):
            return self._call(items)

    def _call(self, items):
        n, L = len(items), max(len(it.tokens) for it in items)
        tok = torch.zeros(n, L, dtype=torch.long)
        for i, it in enumerate(items):
            tok[i, :len(it.tokens)] = torch.from_numpy(it.tokens)
        lens = torch.tensor([len(it.tokens) for it in items])
        st = torch.from_numpy(np.stack([it.style for it in items])).to(self.device)
        s_phon, _ = self.sproj(st)
        feats, _ = self.phon(tok.to(self.device), lens, s_phon, self.sproj.films(st).get('dur'))
        return [torch.repeat_interleave(feats[i, :, :len(it.tokens)], torch.from_numpy(it.frames).to(self.device), dim=-1)
                for i, it in enumerate(items)]


@torch.no_grad()
def expand_from(ck, dec, head):
    """Warm start a wider/deeper DecoderNet + head from a smaller trained one (Net2Net style).
    Width is exact: old channels keep their weights, new channels get fresh incoming weights and zero
    outgoing weights (pointwise columns, head columns), so the old function is unchanged at step 0.
    Depth is near-identity: the extra blocks are spread evenly between the old ones, with its conv branches'
    BN scales at 0 and identity branches at 1, so it passes its input through up to the extra leaky
    ReLU on negatives and BatchNorm's batch statistics."""
    old_sd, new_sd = ck['dec'], dec.state_dict()
    blocks = [m for m in list(dec.a) + list(dec.b)]
    names = [f'a.{i}' for i in range(len(dec.a))] + [f'b.{i}' for i in range(len(dec.b))]
    n_old = len({k.split('.')[1] + k.split('.')[0] for k in old_sd if k[:2] in ('a.', 'b.')})
    half = n_old // 2
    old_names = [f'a.{i}' for i in range(half)] + [f'b.{i}' for i in range(n_old - half)]
    extra = len(blocks) - n_old
    assert extra >= 0, 'fewer new blocks than old ones'
    after = {(j + 1) * n_old // extra for j in range(extra)} if extra else set()   # old-block counts
    slots = []                                           # new block index -> old block name or None
    for i, nm in enumerate(old_names):
        slots.append(nm)
        if i + 1 in after:
            slots.append(None)

    def put(dst, src):                                   # copy the overlapping corner
        idx = tuple(slice(0, n) for n in src.shape)
        dst[idx] = src
    for name, src_name in zip(names, slots):
        blk = dict(blocks[names.index(name)].named_parameters()) | dict(blocks[names.index(name)].named_buffers())
        if src_name is None:
            for bn in ('dw3_bn', 'dw1_bn', 'pw_bn'):
                blk[f'{bn}.weight'].zero_(); blk[f'{bn}.bias'].zero_()
            for bn in ('dw_id', 'pw_id'):
                blk[f'{bn}.weight'].fill_(1); blk[f'{bn}.bias'].zero_()
            continue
        for k, t in blk.items():
            src = old_sd.get(f'{src_name}.{k}')
            if src is None or t.dim() == 0:
                continue
            if k == 'pw.weight':
                t[:src.shape[0], src.shape[1]:] = 0      # old outputs ignore the new channels
            put(t, src)
    put(new_sd['inp.weight'], old_sd['inp.weight']); put(new_sd['inp.bias'], old_sd['inp.bias'])
    w = head.proj.weight
    old_w = ck['head']['proj.weight']
    w[:, old_w.shape[1]:] = 0
    put(w, old_w)
    head.proj.bias.copy_(ck['head']['proj.bias'])
    print(f'expanded {n_old} -> {len(blocks)} blocks: ' + ' '.join(s or 'NEW' for s in slots), flush=True)


class StudentEnergy:
    """Frozen stage-1 F0Net at teacher durations -> its standardized energy contour per utterance ([T], cached).
    --finetune feeds this instead of the teacher's measured energy: the measured contour carries detail of the
    teacher's actual recording (how loud this breath or sibilant was) that no predictor has, and the decoder had
    learned to read voice quality off it, so with predicted energy it sounded dry (2026-10-22 listening test)."""

    def __init__(self, ckpt, device):
        _, self.phon, self.f0net, self.sproj = load_stage1(ckpt)
        for m in (self.phon, self.f0net, self.sproj):
            m.to(device)
        self.device, self.cache = device, {}

    @torch.no_grad()
    def __call__(self, it):
        if it.utt not in self.cache:
            tok = torch.from_numpy(it.tokens).long()[None].to(self.device)
            st = torch.from_numpy(it.style)[None].to(self.device)
            s_phon, s_frame = self.sproj(st)
            films = self.sproj.films(st)
            feats, _ = self.phon(tok, torch.tensor([tok.shape[1]]), s_phon, films.get('dur'))
            frames = torch.from_numpy(it.frames).to(self.device)
            x = torch.repeat_interleave(feats[0], frames, dim=-1)[None]
            x = torch.cat([x, style_channels(s_frame, x.shape[-1])], 1)
            if self.f0net.inp.in_channels == x.shape[1] + POS_CH:
                x = torch.cat([x, position_channels(tok, frames[None], x.shape[-1])], 1)
            self.cache[it.utt] = self.f0net(x, films.get('f0'))[0, 2].float().cpu()
        return self.cache[it.utt]


def style_with(st, z):
    """style [N, 256] + latent: [N, dim] -> [N, 256 + dim]; contours [N, dim, T] -> [N, 256 + dim, T]"""
    if z.dim() == 3:
        return torch.cat([st[:, :, None].expand(-1, -1, z.shape[-1]), z], 1)
    return torch.cat([st, z], 1)


def synth(dec, head, aligned, f0e, hop, length=None, style=None, bf16=False):
    if getattr(head, 'micro_noise', 0):               # eval: the same jitter every call (training: fresh)
        head.gen = None if head.training else torch.Generator(aligned.device).manual_seed(1)
    with torch.autocast('cuda', dtype=torch.bfloat16, enabled=bf16):     # generator convs only; iSTFT stays fp32
        h = head(dec(aligned, f0e, style))
    if getattr(head, 'micro', None) is not None:          # microprosody: the head's last channel shifts the source pitch
        delta = h[:, -1:].float() if getattr(head, 'micro_noise', 0) else MICRO_MAX * torch.tanh(h[:, -1:].float())
        head.last_delta = delta
        h = h[:, :-1]
        f0e = torch.cat([f0e[:, :1] + delta.to(f0e.dtype), f0e[:, 1:]], 1)
    up = getattr(head, 'up', 1)                                          # head at up x the frame rate (hop / up)
    if head.hn_sr:                                                       # eval: the same noise phase every call
        g = None if head.training else torch.Generator(h.device).manual_seed(0)
        return hn_glue(h.float(), upsample_frames(f0e.float(), up), hop // up, head.hn_sr, length=length, generator=g)
    return istft_glue(h.float(), hop // up, length=length)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--stage1', required=True, help='stage-1 checkpoint (PhonemeNet, StyleProj, stats)')
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--qat', action='store_true', help='KPU-style uint8 fake quantization in the decoder (RepDW DecoderNet)')
    ap.add_argument('--head-up', type=int, default=1, help='spectral head at this many x the frame rate (iSTFT hop / head-up)')
    ap.add_argument('--cache-dir', default=str(CACHE), help='int16 audio cache (regenerable; RAM by default)')
    ap.add_argument('--train', default='presets_train')
    ap.add_argument('--val', default='presets_eval')
    ap.add_argument('--keep', default='corpus_work/render_presets/keep.txt')
    ap.add_argument('--sr', type=int, default=24000)
    ap.add_argument('--hop', type=int, default=256)
    ap.add_argument('--ch', type=int, default=256)
    ap.add_argument('--blocks', type=int, default=12)
    ap.add_argument('--seg', type=int, default=96, help='training crop, frames')
    ap.add_argument('--batch', type=int, default=16)
    ap.add_argument('--steps', type=int, default=200000)
    ap.add_argument('--gan-start', type=int, default=5000)
    ap.add_argument('--lr', type=float, default=2e-4)
    ap.add_argument('--mel-w', type=float, default=15.0, help='per mel resolution (3 of them)')
    ap.add_argument('--fm-w', type=float, default=2.0)
    ap.add_argument('--val-every', type=int, default=5000)
    ap.add_argument('--expand', help='warm start from a smaller stage-2 latest.pt (decoder widened/deepened, discriminators reused)')
    ap.add_argument('--finetune', help='start from this stage-2 latest.pt (decoder, head, discriminators, optimisers); step counts from 0')
    ap.add_argument('--student-energy', help="stage-1-format checkpoint: feed its F0Net's energy instead of the teacher's (pitch/voicing stay the teacher's)")
    ap.add_argument('--student-p', type=float, default=0.8, help='fraction of training clips with --student-energy')
    ap.add_argument('--dec-film', type=int, default=0, help='decoder FiLM from the preset style (hidden width; 0 = off). '
                    'With --finetune from a decoder without it, the generator optimiser starts fresh')
    ap.add_argument('--f0-refined', help='refine_f0.py output dir: teacher log-F0 refined on its wav, unsmoothed (for --hn)')
    ap.add_argument('--f0e-from-feat', action='store_true', help="decoder F0/voicing/energy input from each feat npz's "
                    "'f0e' (relabel.py: the student front end's runtime input, exactly as decoder_f0e prepares it, with the "
                    "teacher's re-render of it as the target)")
    ap.add_argument('--micro', action='store_true', help='with --hn: the decoder predicts a microprosody pitch offset for its '
                    'harmonic source; with --f0e-from-feat --f0-refined the input stays the contour and the measured-minus-'
                    'contour pitch supervises the offset')
    ap.add_argument('--micro-w', type=float, default=20.0, help='L1 weight of the microprosody target (log-F0 units)')
    ap.add_argument('--micro-gan', type=int, default=0, metavar='NZ', help='with --hn: a stochastic jitter generator (NZ noise '
                    'channels) trained by the adversarial loss only: the mel and feature-matching losses compare with one '
                    'target and would pull the jitter to zero. Input stays the contour; no pitch target.')
    ap.add_argument('--hn', action='store_true', help='harmonic-plus-noise head (model.hn_glue): phase from an F0-driven '
                    'harmonic source + per-bin aperiodicity gate. With --finetune from a plain head: magnitude rows '
                    'copied, phase correction identity, generator optimiser fresh')
    ap.add_argument('--dec-kind', default='repdw', choices=('repdw', 'dense'),
                    help='dense: shallow-wide RepVGG decoder with F0/energy re-injected per block (DenseDecoderNet)')
    ap.add_argument('--no-reinject', action='store_true', help='dense decoder without per-block F0/energy')
    ap.add_argument('--dec-norm', action='store_true', help='dense decoder: per-block instance norm over the whole line '
                    "(the teacher's AdaIN); training runs the decoder on whole lines and crops its output")
    ap.add_argument('--bf16', action='store_true', help='generator forward under bf16 autocast (the discriminators already are)')
    ap.add_argument('--train-encoder', type=float, default=0.0, metavar='LR_SCALE',
                    help="give the decoder its own copy of PhonemeNet and train it under the audio loss at this fraction of "
                         "--lr (0 = frozen stage-1 features); saved as 'enc_phon'. F0Net keeps the frozen original")
    ap.add_argument('--head-rank', type=int, default=0, help='spectral head projection factored through this many channels '
                    '(SpectralHead rank); from a full-rank --finetune it starts at the activation-aware rank-r fit')
    ap.add_argument('--freeze-dec', action='store_true', help='train the spectral head only (decoder frozen, eval mode)')
    ap.add_argument('--dec-latent', type=int, default=0, help='with --dec-film: a learned per-line voice latent (LineLatent, '
                    'this many numbers) from the target line\'s own audio, appended to the FiLM input')
    ap.add_argument('--eval-latents', default='', help='with a trained --dec-latent run in --out: the real_styles.npz '
                    'holding each of her lines\' game; prints P1/P2 separation and the mel loss with fixed latents, then exits')
    ap.add_argument('--latent-contour', type=int, default=0, help='with --dec-latent: keep the latent over time, one '
                    'value per this many frames (ContourLatent; 24 = 256 ms), read per frame by the FiLM. 0: one per line')
    ap.add_argument('--latent-noise', type=float, default=0.1, help='training: Gaussian noise on the latent')
    ap.add_argument('--latent-drop', type=float, default=0.1, help='training: share of lines with the latent zeroed')
    ap.add_argument('--real-work', help="her recordings (real_prep.py dir: render/feat, render/wav, manifests/real_*.jsonl) "
                    'mixed into training and validated separately')
    ap.add_argument('--real-refined', help='refine_f0.py output for the real lines')
    ap.add_argument('--real-p', type=float, default=0.25, help='share of each batch drawn from her lines')
    ap.add_argument('--device', default='cuda')
    args = ap.parse_args()
    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    (out / 'config.json').write_text(json.dumps(vars(args), indent=1))
    dev = torch.device(args.device)
    torch.backends.cuda.matmul.allow_tf32 = torch.backends.cudnn.allow_tf32 = True
    torch.backends.cudnn.benchmark = True      # fixed-size training crops; validate() turns it off (every length differs)

    cfg1, phon, _, sproj = load_stage1(args.stage1)        # sets the preset centroids (style = preset centre)
    work = Path(args.work)
    keep = Path(args.keep)
    train = load_split(work / 'render', [work / 'manifests' / f'{args.train}.jsonl'], keep, args.sr, args.hop)
    val = load_split(work / 'render', [work / 'manifests' / f'{args.val}.jsonl'], keep, args.sr, args.hop)
    stats = Stats.__new__(Stats); stats.e_mean, stats.e_std = cfg1['stats']['e_mean'], cfg1['stats']['e_std']
    train = [it for it in train if int(it.frames.sum()) >= args.seg]
    print(f'train {len(train)} val {len(val)}', flush=True)
    audio = load_audio(train + val, work / 'render', args.sr,
                       Path(args.cache_dir).expanduser() /
                       (f'audio_{args.train}_{args.sr}.npy' if work.name == 'corpus_work' else f'audio_{work.name}_{args.train}_{args.sr}.npy'))
    f0e_cache, micro_cache = {}, {}
    real_tr, real_va, real_u = [], [], set()
    if args.real_work:          # her lines: her audio, her aligned durations, pitch refined on her wav
        rw = Path(args.real_work).expanduser()
        real_tr = [it for it in load_split(rw / 'render', [rw / 'manifests/real_train.jsonl'], None, args.sr, args.hop)
                   if int(it.frames.sum()) >= args.seg]
        real_va = load_split(rw / 'render', [rw / 'manifests/real_val.jsonl'], None, args.sr, args.hop)
        real_u = {it.utt for it in real_tr + real_va}
        audio = {**audio, **load_audio(real_tr + real_va, rw / 'render', args.sr,
                                       Path(args.cache_dir).expanduser() / f'audio_real_{rw.name}_{args.sr}.npy')}
        print(f'her lines: {len(real_tr)} train, {len(real_va)} val', flush=True)
    lat = None
    if args.dec_latent:
        assert args.dec_film, '--dec-latent feeds the decoder FiLM: set --dec-film'
        from tools.student.model import LineLatent, ContourLatent
        lat = (ContourLatent(args.dec_latent, args.latent_contour, args.sr) if args.latent_contour
               else LineLatent(args.dec_latent, args.sr)).to(dev)

    def latent_of(items, train_mode, Ts=None):
        """[N, dim] from each line's whole recording (noise + dropout in training). --latent-contour: a list of
        [dim, T] contours, one per line, T = that line's decoder frames (Ts)"""
        wav = lambda it: torch.from_numpy(np.asarray(audio[it.utt], np.float32) / 32768.0).to(dev)
        if args.latent_contour:
            zs = [lat(wav(it), T) for it, T in zip(items, Ts)]
            if train_mode:
                keep = (torch.rand(len(items)) >= args.latent_drop).tolist()
                zs = [(z + args.latent_noise * torch.randn_like(z)) * float(k) for z, k in zip(zs, keep)]
            return zs
        z = torch.stack([lat(wav(it)) for it in items])
        if train_mode:
            z = z + args.latent_noise * torch.randn_like(z)
            z = z * (torch.rand(len(items), 1, device=dev) >= args.latent_drop).float()
        return z

    enc = Encoder(copy.deepcopy(phon) if args.train_encoder else phon, sproj, dev)
    enc.trainable = bool(args.train_encoder)
    enc_p = list(enc.phon.parameters()) if args.train_encoder else []
    for q in enc_p:
        q.requires_grad_(True)
    if enc_p and enc.phon.lstm is not None:
        enc.phon.lstm.train()     # cuDNN RNN backward needs train mode; one layer, no dropout, so same output
    assert args.dec_kind == 'repdw' or not (args.expand or args.dec_film), '--expand/--dec-film are DecoderNet only'
    assert not args.dec_norm or args.dec_kind == 'dense', '--dec-norm needs --dec-kind dense'
    dec = make_decoder(vars(args)).to(dev)
    head = SpectralHead(ch=args.ch, hn_sr=args.sr if args.hn else 0, micro=args.micro or bool(args.micro_gan),
                        micro_noise=args.micro_gan, up=args.head_up, rank=args.head_rank).to(dev)
    disc = Discriminators().to(dev)
    mel = MelLoss(args.sr).to(dev)
    micro_p = list(head.micro.parameters()) if args.micro_gan else []
    if args.freeze_dec:
        dec.requires_grad_(False)
    rest = [p for p in ([] if args.freeze_dec else list(dec.parameters())) + list(head.parameters()) if all(p is not q for q in micro_p)]
    rest += list(lat.parameters()) if lat is not None else []
    lowrank_from = None                            # full-rank head state to fit once f0e_of exists
    opt_g = torch.optim.AdamW([{'params': rest}] + ([{'params': micro_p, 'lr_scale': 0.1}] if micro_p else []),
                              args.lr, betas=(0.8, 0.99), fused=dev.type == 'cuda')   # fused: no per-parameter syncs
    opt_d = torch.optim.AdamW(disc.parameters(), args.lr, betas=(0.8, 0.99), fused=dev.type == 'cuda')
    step = 0
    if (out / 'latest.pt').exists():
        ck = torch.load(out / 'latest.pt', map_location=dev, weights_only=False)
        dec.load_state_dict(ck['dec']); head.load_state_dict(ck['head']); disc.load_state_dict(ck['disc'])
        if lat is not None:
            lat.load_state_dict(ck['lat'])
        if not enc_p:                              # with --train-encoder: loaded below, once its group exists
            opt_g.load_state_dict(ck['opt_g'])
        opt_d.load_state_dict(ck['opt_d']); step = ck['step']
        if 'enc_phon' in ck:
            enc.phon.load_state_dict(ck['enc_phon'])
        print(f'resumed at step {step}', flush=True)
    elif args.finetune:
        ck = torch.load(Path(args.finetune).expanduser(), map_location=dev, weights_only=False)
        missing, _ = dec.load_state_dict(ck['dec'], strict=False)
        assert all(k.startswith(('film.', 'fq_')) or '.fq.' in k for k in missing), missing
        missing = [k for k in missing if not (k.startswith('fq_') or '.fq.' in k)]   # QAT buffers: optimiser state still fits
        plain_to_hn = args.hn and ck['head']['proj.weight'].shape[0] != head.proj.weight.shape[0]
        if plain_to_hn:
            head.load_plain(ck['head'])
        elif args.head_rank and 'down.weight' not in ck['head']:
            lowrank_from = ck['head']; missing = list(missing) + ['down.weight']
        else:
            hm, _ = head.load_state_dict(ck['head'], strict=False)
            assert all(k.startswith(('micro.', 'up_dw.')) for k in hm), hm
            missing = list(missing) + hm               # new head parameters: the generator optimiser starts fresh
        disc.load_state_dict(ck['disc']); opt_d.load_state_dict(ck['opt_d'])
        if 'enc_phon' in ck and args.train_encoder:
            enc.phon.load_state_dict(ck['enc_phon'])
        if not missing and not plain_to_hn:
            opt_g.load_state_dict(ck['opt_g'])
        print(f"fine-tuning from {args.finetune} (step {ck['step']})", flush=True)
    elif args.expand:
        ck = torch.load(Path(args.expand).expanduser(), map_location=dev, weights_only=False)
        expand_from(ck, dec, head)
        disc.load_state_dict(ck['disc']); opt_d.load_state_dict(ck['opt_d'])
    if enc_p:      # added after any optimiser state is loaded, so the decoder's Adam moments carry over
        opt_g.add_param_group({'params': enc_p, 'lr_scale': args.train_encoder})
        if (out / 'latest.pt').exists():
            opt_g.load_state_dict(ck['opt_g'])
    decay = lambda s: 0.5 ** (s / 100000)                  # halve every 100k steps
    rng = np.random.default_rng(step)
    hop, seg, half = args.hop, args.seg, args.hop // 2
    seg_len = (seg - 1) * hop
    log = open(out / 'log.jsonl', 'a')
    t0, acc = time.time(), {}

    def f0e_of(it):
        if it.utt in real_u and it.utt not in f0e_cache:     # her lines: no f0e in their feat; her pitch, refined
            f0e_cache[it.utt] = teacher_f0e(it, stats, args.real_refined)
        if it.utt not in f0e_cache:
            if args.f0e_from_feat:
                f = packed.load(work / 'render' / 'feat' / f'{it.utt}.npz')['f0e'].astype(np.float32)
                if args.f0_refined:       # the target wav's measured pitch on voiced frames, unsmoothed: the teacher's
                    r = packed.load(Path(args.f0_refined).expanduser() / f'{it.utt}.npy')    # render wanders +-23 c
                    r = np.pad(r, (0, max(0, f.shape[1] - len(r))))[:f.shape[1]]          # from its F0 input
                    v = (f[1] > 0) & (r > 0)
                    if args.micro or args.micro_gan:   # input stays the contour (the L1 path also keeps the target)
                        micro_cache[it.utt] = np.where(v, np.log(np.maximum(r, 1.0)) - f[0], np.nan).astype(np.float32)
                    else:
                        f[0] = np.where(v, np.log(np.maximum(r, 1.0)), f[0])
                f0e_cache[it.utt] = torch.from_numpy(f)
            else:
                f0e_cache[it.utt] = teacher_f0e(it, stats, args.f0_refined)
        return f0e_cache[it.utt]

    stu_e = StudentEnergy(args.student_energy, dev) if args.student_energy else None

    def f0e_train(it):
        f = f0e_of(it)
        if stu_e is None or rng.random() >= args.student_p:
            return f
        f = f.clone(); f[2] = stu_e(it)
        return f

    def f0e_val(it):                                     # what the device feeds (with --student-energy)
        if stu_e is None:
            return f0e_of(it)
        f = f0e_of(it).clone(); f[2] = stu_e(it)
        return f

    if lowrank_from is not None:                        # rank-r fit on the full head's inputs over 64 training crops
        full = SpectralHead(ch=args.ch, hn_sr=head.hn_sr, up=args.head_up).to(dev).eval()
        full.load_state_dict(lowrank_from)
        feats = []
        hk = full.proj.register_forward_hook(lambda m, i, o: feats.append(i[0].transpose(0, 1).reshape(args.ch, -1)))
        was = dec.training; dec.eval()
        with torch.no_grad():
            for _ in range(8):
                items = [train[i] for i in rng.integers(len(train), size=8)]
                for it, a in zip(items, enc(items)):
                    s = int(rng.integers(a.shape[-1] - seg + 1))
                    full(dec(a[None, :, s:s + seg], f0e_of(it)[None, :, s:s + seg].to(dev), torch.from_numpy(it.style)[None].to(dev)))
        hk.remove(); dec.train(was)
        head.init_lowrank(lowrank_from, torch.cat(feats, 1))
        print(f'head: rank-{args.head_rank} fit on {sum(f.shape[1] for f in feats)} frames', flush=True)
    if args.eval_latents:                               # a trained latent run: what a fixed latent does at deployment
        eval_latents(dec, head, enc, val, f0e_val, audio, mel, args, out, log, lat, latent_of, real_tr, real_va, train)
        return
    if args.finetune and step == 0:                     # the starting point on the same validation inputs
        validate(dec, head, enc, val, f0e_val, audio, mel, args, out, 0, log, lat=lat, latent_of=latent_of, real_va=real_va)
    while step < args.steps:
        items = [real_tr[rng.integers(len(real_tr))] if real_tr and rng.random() < args.real_p else train[rng.integers(len(train))]
                 for _ in range(args.batch)]
        aligned = enc(items)
        xs, fs, ys, ms, whole = [], [], [], [], []
        for it, a in zip(items, aligned):
            T = a.shape[-1]
            s = int(rng.integers(T - seg + 1))
            xs.append(a[:, s:s + seg])
            ff = f0e_train(it)
            fs.append(ff[:, s:s + seg])
            whole.append((a, ff, s))
            if args.micro and not args.micro_gan:
                ms.append(torch.from_numpy(micro_cache[it.utt][s:s + seg]))
            w = audio[it.utt]
            a0 = s * hop + half
            y = np.zeros(seg_len, np.float32)
            chunk = w[a0:a0 + seg_len]
            y[:len(chunk)] = chunk / 32768.0
            ys.append(torch.from_numpy(y))
        x, f, y = torch.stack(xs), torch.stack(fs).to(dev), torch.stack(ys).to(dev)[:, None]
        st = torch.from_numpy(np.stack([it.style for it in items])).to(dev)
        if lat is not None and args.latent_contour:     # the line's own contour, cropped like the input
            zs = latent_of(items, True, [a.shape[-1] for a, _, _ in whole])
            st = style_with(st, torch.stack([z[:, s0:s0 + seg] for z, (_, _, s0) in zip(zs, whole)]))
        elif lat is not None:              # the line's own voice latent rides along with the style into the FiLM
            st = torch.cat([st, latent_of(items, True)], 1)
        for g in opt_g.param_groups + opt_d.param_groups:
            g['lr'] = args.lr * decay(step) * g.get('lr_scale', 1.0)       # the jitter channel learns 10x slower
        dec_step = dec
        if args.freeze_dec:            # fixed decoder: eval mode (QAT ranges stay put), no graph
            dec.eval()
            def dec_step(*a):
                with torch.no_grad():
                    return dec(*a)
        if args.dec_norm:              # whole lines through the decoder (line statistics), then the same crops
            Tm = -(-max(a.shape[-1] for a, _, _ in whole) // 64) * 64     # few distinct shapes for cudnn.benchmark
            xa = torch.stack([F.pad(a, (0, Tm - a.shape[-1])) for a, _, _ in whole])
            fa = torch.stack([F.pad(ff, (0, Tm - ff.shape[-1])) for _, ff, _ in whole]).to(dev)
            mk = torch.stack([(torch.arange(Tm) < a.shape[-1]).float()[None] for a, _, _ in whole]).to(dev)
            with torch.autocast('cuda', dtype=torch.bfloat16, enabled=args.bf16):
                hw = dec(xa, fa, st, mk)
            hc = torch.stack([hw[i, :, s0:s0 + seg] for i, (_, _, s0) in enumerate(whole)])
            dec_step = lambda *_: hc
        y_hat = synth(dec_step, head, x, f, hop, seg_len, st, args.bf16)[:, None]
        gan = step >= args.gan_start
        if gan:
            opt_d.zero_grad(set_to_none=True)
            ld = d_loss(disc(y), disc(y_hat.detach()))
            ld.backward()
            torch.nn.utils.clip_grad_norm_(disc.parameters(), 100.0)
            opt_d.step()
        lm = mel(y_hat.squeeze(1), y.squeeze(1))
        loss = args.mel_w * lm
        if args.micro and not args.micro_gan:
            mt = torch.stack(ms).to(dev); ok = ~torch.isnan(mt)
            lmi = (head.last_delta[:, 0][ok] - mt[ok]).abs().mean() if ok.any() else lm.new_zeros(())
            loss = loss + args.micro_w * lmi
        if gan:
            real, fake = disc(y), disc(y_hat)
            lg, lf = g_loss(fake), fm_loss(real, fake)
            loss = loss + lg + args.fm_w * lf
        opt_g.zero_grad(set_to_none=True)
        if args.micro_gan and gan:     # the jitter generator learns from the adversarial loss alone
            mp = list(head.micro.parameters())
            g_adv = torch.autograd.grad(lg, mp, retain_graph=True)
            loss.backward()
            for p_, g_ in zip(mp, g_adv):
                p_.grad = g_
        else:
            loss.backward()
        torch.nn.utils.clip_grad_norm_(list(dec.parameters()) + list(head.parameters()) + enc_p
                                       + (list(lat.parameters()) if lat is not None else []), 100.0)
        opt_g.step()
        step += 1
        logs = (('mel', lm), ) + ((('micro_c', lmi * 1200 / math.log(2)),) if args.micro and not args.micro_gan else ())
        logs += ((('jitter_c', head.last_delta.detach().abs().mean() * 1200 / math.log(2)),) if args.micro_gan else ())
        for k, v in logs + ((('d', ld), ('g', lg), ('fm', lf)) if gan else ()):
            acc[k] = acc.get(k, 0.0) + float(v.detach())
        acc['n'] = acc.get('n', 0) + 1
        if step % 200 == 0:
            rec = {'step': step, 'sec': round(time.time() - t0, 1), **{k: round(v / acc['n'], 4) for k, v in acc.items() if k != 'n'}}
            print(rec, flush=True)
            log.write(json.dumps(rec) + '\n'); log.flush()
            acc, t0 = {}, time.time()
        if step % args.val_every == 0 or step == args.steps:
            validate(dec, head, enc, val, f0e_val, audio, mel, args, out, step, log, lat=lat, latent_of=latent_of, real_va=real_va)
            state = {'dec': dec.state_dict(), 'head': head.state_dict(), 'disc': disc.state_dict(),
                     'opt_g': opt_g.state_dict(), 'opt_d': opt_d.state_dict(), 'step': step,
                     'config': vars(args), 'stats': cfg1['stats'], **({'lat': lat.state_dict()} if lat is not None else {})}
            if enc_p:
                state['enc_phon'] = enc.phon.state_dict()
            torch.save(state, out / 'latest.pt')
            if step % (4 * args.val_every) == 0:
                torch.save({k: state[k] for k in ('dec', 'head', 'step', 'config', 'stats', 'enc_phon', 'lat') if k in state},
                           out / f'step_{step:06d}.pt')


@torch.no_grad()
def validate(dec, head, enc, val, f0e_of, audio, mel, args, out, step, log, n=40, n_wav=6, lat=None, latent_of=None, real_va=()):
    dec.eval(); head.eval(); torch.backends.cudnn.benchmark = False
    if lat is not None:
        lat.eval()
    hop, half = args.hop, args.hop // 2
    sd = out / 'samples' / f'step_{step:06d}'
    sd.mkdir(parents=True, exist_ok=True)

    def run(picks, tag, z_mode, n_save):
        losses = []
        for i, it in enumerate(picks):
            a = enc([it])[0][None]
            T = a.shape[-1]
            st = torch.from_numpy(it.style)[None].to(a.device)
            if lat is not None:
                st = style_with(st, _z(latent_of, z_mode, it, T, args, a.device))
            y_hat = synth(dec, head, a, f0e_of(it)[None].to(a.device), hop, (T - 1) * hop, st)[0]
            w = audio[it.utt][half:half + (T - 1) * hop] / 32768.0
            y = torch.zeros_like(y_hat); y[:len(w)] = torch.from_numpy(np.asarray(w, np.float32))
            losses.append(float(mel(y_hat[None], y[None])))
            if i < n_save:
                wavfile.write(sd / f'{it.utt}_{tag}.wav', args.sr, (y_hat.clamp(-1, 1).cpu().numpy() * 32767).astype(np.int16))
                ref = out / 'samples' / 'reference' / f'{it.utt}.wav'
                if not ref.exists():
                    ref.parent.mkdir(parents=True, exist_ok=True)
                    wavfile.write(ref, args.sr, (y.cpu().numpy() * 32767).astype(np.int16))
        return round(float(np.mean(losses)), 4)

    # spread the listening set over the presets
    picks = sorted(val, key=lambda it: it.utt)[:: max(1, len(val) // n)][:n]
    rec = {'step': step, 'val_mel': run(picks, 'student', 'own', n_wav)}
    if real_va:
        rec['val_mel_her'] = run(real_va, 'her_own', 'own', 8)
        if lat is not None:
            rec['val_mel_her_no_latent'] = run(real_va, 'her_none', 'none', 8)
    print('VAL', rec, flush=True)
    log.write(json.dumps(rec) + '\n'); log.flush()
    dec.train(); head.train(); torch.backends.cudnn.benchmark = True
    if lat is not None:
        lat.train()


@torch.no_grad()
def eval_latents(dec, head, enc, val, f0e_of, audio, mel, args, out, log, lat, latent_of, real_tr, real_va, train):
    """Latents of her training lines by game, then her held-out lines rendered with: their own latent, zero, the mean
    of all her lines, their game's mean, the other game's mean (the swap test). Teacher lines: own, zero, teacher mean."""
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import cross_val_score
    rs = np.load(Path(args.eval_latents).expanduser())
    game = dict(zip(map(str, rs['ids']), map(str, rs['games'])))
    if lat is None:                                     # a run without a latent: the same lines, for comparison
        p1_va = [it for it in real_va if game[it.utt] == 'glados_p1']
        p2_va = [it for it in real_va if game[it.utt] != 'glados_p1']
        rec = {f'her_{t}': _run_mode(dec, head, enc, items, f0e_of, audio, mel, args, None, None, None,
                                     out / 'samples' / 'eval_latents' / 'plain') for t, items in (('p1', p1_va), ('p2', p2_va))}
        print('EVAL', json.dumps(rec), flush=True)
        return
    lat.eval()
    if args.latent_contour:     # per line: the contour's mean (the constant a reader could feed); contours kept
        Tl = lambda it: len(audio[it.utt]) // args.hop
        cont = {it.utt: latent_of([it], False, [Tl(it)])[0].cpu().numpy() for it in real_tr + real_va}
        np.savez(out / 'contours.npz', **cont)
        zs = lambda items: np.stack([latent_of([it], False, [Tl(it)])[0].mean(-1).cpu().numpy() for it in items])
        within = np.mean([c.std(-1).mean() for c in cont.values()])
        print('contour: mean within-line sd', round(float(within), 3), flush=True)
    else:
        zs = lambda items: torch.cat([latent_of([it], False) for it in items]).cpu().numpy()
    z_her = zs(real_tr)
    g_her = np.array([game[it.utt] == 'glados_p1' for it in real_tr])
    rng = np.random.default_rng(0)
    t_items = [train[i] for i in rng.choice(len(train), 400, replace=False)]
    z_t = zs(t_items)
    acc = cross_val_score(LogisticRegression(max_iter=2000, class_weight='balanced'), z_her, g_her, cv=5,
                          scoring='balanced_accuracy')
    m = {'p1': z_her[g_her].mean(0), 'p2': z_her[~g_her].mean(0), 'all': z_her.mean(0), 'teacher': z_t.mean(0)}
    sd = z_her.std(0).mean()
    print('latent std per dim', np.round(z_her.std(0), 3), 'teacher', np.round(z_t.std(0), 3))
    print('P1/P2 balanced acc (5-fold)', round(float(acc.mean()), 3),
          '| |p1-p2| / mean sd', round(float(np.linalg.norm(m['p1'] - m['p2']) / sd), 2),
          '| |her-teacher| / sd', round(float(np.linalg.norm(m['all'] - m['teacher']) / sd), 2))
    np.savez(out / 'latents.npz', z_her=z_her, p1=g_her, z_teacher=z_t, **{f'mean_{k}': v for k, v in m.items()})
    T = lambda v: (lambda it: torch.from_numpy(v)[None].to(next(dec.parameters()).device))
    own_game = lambda it: T(m['p1' if game[it.utt] == 'glados_p1' else 'p2'])(it)
    swap = lambda it: T(m['p2' if game[it.utt] == 'glados_p1' else 'p1'])(it)
    p1_va = [it for it in real_va if game[it.utt] == 'glados_p1']
    p2_va = [it for it in real_va if game[it.utt] != 'glados_p1']
    picks = sorted(val, key=lambda it: it.utt)[:: max(1, len(val) // 40)][:40]
    modes = {'own': 'own', 'zero': None, 'mean_all': T(m['all']), 'mean_game': own_game, 'swap': swap}
    vd = out / 'samples' / 'eval_latents'
    rec = {}
    import shutil
    for k, z in modes.items():                    # validate()'s renderer, one mode at a time
        for tag, items in (('p1', p1_va), ('p2', p2_va)):
            rec[f'her_{tag}_{k}'] = _run_mode(dec, head, enc, items, f0e_of, audio, mel, args, lat, latent_of, z,
                                              vd / k if tag == 'p1' or k in ('mean_game', 'swap', 'own') else None)
    for k, z in (('own', 'own'), ('zero', None), ('teacher_mean', T(m['teacher']))):
        rec[f'teacher_{k}'] = _run_mode(dec, head, enc, picks, f0e_of, audio, mel, args, lat, latent_of, z, None)
    print('EVAL', json.dumps(rec), flush=True)
    log.write(json.dumps({'eval_latents': rec}) + '\n'); log.flush()


def _z(latent_of, z_mode, it, T, args, dev):
    """the latent for one line: 'own' (its own, a contour [1, dim, T] with --latent-contour), a function (a constant
    [1, dim]), or None (zeros)"""
    if z_mode == 'own':
        return latent_of([it], False, [T])[0][None] if args.latent_contour else latent_of([it], False)
    if callable(z_mode):
        return z_mode(it)
    return torch.zeros(1, args.dec_latent, device=dev)


def _run_mode(dec, head, enc, items, f0e_of, audio, mel, args, lat, latent_of, z_mode, save_dir, n_save=12):
    dec.eval(); head.eval()
    hop, half = args.hop, args.hop // 2
    losses = []
    for i, it in enumerate(items):
        a = enc([it])[0][None]
        T = a.shape[-1]
        st = torch.from_numpy(it.style)[None].to(a.device)
        if lat is not None:
            st = style_with(st, _z(latent_of, z_mode, it, T, args, a.device))
        y_hat = synth(dec, head, a, f0e_of(it)[None].to(a.device), hop, (T - 1) * hop, st)[0]
        w = audio[it.utt][half:half + (T - 1) * hop] / 32768.0
        y = torch.zeros_like(y_hat); y[:len(w)] = torch.from_numpy(np.asarray(w, np.float32))
        losses.append(float(mel(y_hat[None], y[None])))
        if save_dir is not None and i < n_save:
            save_dir.mkdir(parents=True, exist_ok=True)
            wavfile.write(save_dir / f'{it.utt}.wav', args.sr, (y_hat.clamp(-1, 1).cpu().numpy() * 32767).astype(np.int16))
    return round(float(np.mean(losses)), 4)


if __name__ == '__main__':
    main()
