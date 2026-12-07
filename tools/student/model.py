"""Compact StyleTTS-shaped student (docs/SPEC.md), K210-legal by construction.

Exported networks, with CPU stages between them (int8 output strategy):

  PhonemeNet   phonemes -> text encoder -> (encoder features, log-durations)
               phoneme rate, CPU on both targets; may use a small BiLSTM
  [length regulator, CPU]
  F0Net        aligned features -> log-F0, voicing logit, energy        (accelerator)
  [smooth_f0, CPU float]
  DecoderNet   aligned features + smoothed F0/energy -> features        (accelerator,
               ends at its last int8 feature layer)
  [SpectralHead, CPU float: 257 log-magnitudes + 257 (cos, sin) pairs]
  [istft_glue: normalize the phase pair, iSTFT + overlap-add]

Frame-rate blocks are either dense residual conv-k3 (ConvBlock; the Pi is happy)
or RepDWBlock: depthwise-separable, trained with MobileOne-style parallel branches
(k3 + k1 + identity, each with BN) and folded by reparameterize() into one plain
depthwise k3 + pointwise 1x1 pair with no adds, which is what fits the K210
(docs/student-smoke-test.md). With layout='k210' every Conv1d is exported as a
Conv2d on [N, C, 1, T] (3x3 kernel, only the middle row non-zero).
"""
import math

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

N_TOKENS = 178        # StyleTTS2's symbol table (text_utils.py)
N_FFT, N_BINS = 512, 257
F0_OUT = 3            # log-F0, voicing logit, energy
STYLE_DIM = 256       # teacher style: 128 acoustic + 128 prosodic
STYLE_CH = 16         # constant style channels fed to the frame-rate networks
POS_CH = 4            # frame position channels (position_channels)
SPACE_TOKEN = 16      # ' ' in StyleTTS2's symbol table; 1..15 are punctuation (phrase breaks)


# ---------------------------------------------------------------------------
# blocks

class ConvBlock(nn.Module):
    """x + act(bn(conv_k3(x))): dense residual block (phoneme rate, or the Pi)."""

    def __init__(self, ch, act='leaky'):
        super().__init__()
        self.conv = nn.Conv1d(ch, ch, 3, padding=1, bias=False)
        self.bn = nn.BatchNorm1d(ch)
        self.act = nn.LeakyReLU(0.1) if act == 'leaky' else nn.ReLU()

    def forward(self, x, film=None):              # film: (gamma, beta), each [N, ch, 1]
        y = self.bn(self.conv(x))
        if film is not None:
            y = y * film[0] + film[1]
        return x + self.act(y)


class RepDWBlock(nn.Module):
    """Depthwise-separable block with reparameterizable branches.

    training: act(BN(dw_k3 x) + BN(dw_k1 x) + BN(x))  then  act(BN(pw x) + BN(x))
    deployed: act(dw_k3' x)  then  act(pw' x)   (plain chain: no adds on the KPU)
    """

    def __init__(self, ch, act='leaky'):
        super().__init__()
        self.ch = ch
        self.dw3, self.dw3_bn = nn.Conv1d(ch, ch, 3, padding=1, groups=ch, bias=False), nn.BatchNorm1d(ch)
        self.dw1, self.dw1_bn = nn.Conv1d(ch, ch, 1, groups=ch, bias=False), nn.BatchNorm1d(ch)
        self.dw_id = nn.BatchNorm1d(ch)
        self.pw, self.pw_bn = nn.Conv1d(ch, ch, 1, bias=False), nn.BatchNorm1d(ch)
        self.pw_id = nn.BatchNorm1d(ch)
        self.act = nn.LeakyReLU(0.1) if act == 'leaky' else nn.ReLU()
        self.deployed = None                      # (dw, pw) after reparameterize()
        self.fq = None                            # enable_qat: fake quantization after each activation

    def _q(self, i, y):
        return y if self.fq is None else self.fq[i](y)

    def forward(self, x, film=None):              # film: (g1, b1, g2, b2), each [N, ch, 1]
        if self.deployed is not None:
            dw, pw = self.deployed
            a = dw(x)
            if film is not None:
                a = a * film[0] + film[1]
            a = pw(self._q(0, self.act(a)))
            if film is not None:
                a = a * film[2] + film[3]
            return self._q(1, self.act(a))
        a = self.dw3_bn(self.dw3(x)) + self.dw1_bn(self.dw1(x)) + self.dw_id(x)
        if film is not None:
            a = a * film[0] + film[1]
        y = self._q(0, self.act(a))
        a = self.pw_bn(self.pw(y)) + self.pw_id(y)
        if film is not None:
            a = a * film[2] + film[3]
        return self._q(1, self.act(a))

    @torch.no_grad()
    def fold_film(self, film):
        """Bake one style's FiLM (batch 1) into the deployed convs: per-preset weights, no runtime cost."""
        dw, pw = self.deployed
        g1, b1, g2, b2 = (f.reshape(-1) for f in film)
        dw.weight.mul_(g1[:, None, None]); dw.bias.mul_(g1).add_(b1)
        pw.weight.mul_(g2[:, None, None]); pw.bias.mul_(g2).add_(b2)

    @staticmethod
    def _bn(bn):
        scale = bn.weight / torch.sqrt(bn.running_var + bn.eps)
        return scale, bn.bias - bn.running_mean * scale

    @torch.no_grad()
    def reparameterize(self):
        ch = self.ch
        # depthwise: k3 + k1 (centre tap) + identity (centre tap 1)
        w = torch.zeros(ch, 1, 3)
        b = torch.zeros(ch)
        s, c = self._bn(self.dw3_bn); w += self.dw3.weight * s[:, None, None]; b += c
        s, c = self._bn(self.dw1_bn); w[:, :, 1] += self.dw1.weight[:, :, 0] * s[:, None]; b += c
        s, c = self._bn(self.dw_id); w[:, 0, 1] += s; b += c
        dw = nn.Conv1d(ch, ch, 3, padding=1, groups=ch, bias=True)
        dw.weight.copy_(w); dw.bias.copy_(b)
        # pointwise: 1x1 + identity
        s, c = self._bn(self.pw_bn); pw_w = self.pw.weight * s[:, None, None]; pw_b = c.clone()
        s, c = self._bn(self.pw_id); pw_w = pw_w + torch.diag(s)[:, :, None]; pw_b += c
        pw = nn.Conv1d(ch, ch, 1, bias=True)
        pw.weight.copy_(pw_w); pw.bias.copy_(pw_b)
        self.deployed = nn.ModuleList([dw, pw])
        for name in ('dw3', 'dw3_bn', 'dw1', 'dw1_bn', 'dw_id', 'pw', 'pw_bn', 'pw_id'):
            delattr(self, name)


class FakeQuant(nn.Module):
    """Quantization-aware training (2026-10-27): uint8 asymmetric fake quantization over one range per tensor (or one
    per channel with `channels`), as the KPU quantizes every layer's output (tools/k210/kpu.py). Ranges are running
    min / max (momentum 0.01, first batch sets them) while training, frozen in eval. Straight-through gradient. A
    plain int8 export of the dense 384x6 decoder lost the features to ~15 dB SNR (k210_decoder.py): error builds
    up layer by layer when 384 channels share one 8-bit range."""

    def __init__(self, channels=0, momentum=0.01):
        super().__init__()
        n = max(channels, 1)
        self.channels, self.momentum = channels, momentum
        self.register_buffer('lo', torch.zeros(n)); self.register_buffer('hi', torch.zeros(n))
        self.register_buffer('seen', torch.zeros((), dtype=torch.bool))

    def forward(self, x):
        if self.training:
            with torch.no_grad():
                xf = x.detach().float()
                lo, hi = (xf.amin((0, 2)), xf.amax((0, 2))) if self.channels else (xf.min()[None], xf.max()[None])
                if not bool(self.seen):
                    self.lo.copy_(lo); self.hi.copy_(hi); self.seen.fill_(True)
                else:
                    self.lo.lerp_(lo, self.momentum); self.hi.lerp_(hi, self.momentum)
        if not bool(self.seen):
            return x
        lo, hi = (self.lo[None, :, None], self.hi[None, :, None]) if self.channels else (self.lo, self.hi)
        scale = 255.0 / (hi - lo).clamp(min=1e-6)
        xq = torch.round((x.float() - lo) * scale).clamp(0, 255) / scale + lo
        return x + (xq.to(x.dtype) - x).detach()


def enable_qat(dec):
    """Attach KPU-style fake quantization to a DecoderNet: input (per channel, as the CPU-side input scaling), the
    1x1 input projection's output, and both activations of every RepDW block (dw -> act, pw -> act)."""
    assert isinstance(dec, DecoderNet) and dec.down is None, 'QAT: plain RepDW DecoderNet only'
    dec.fq_in = FakeQuant(dec.inp.in_channels)
    dec.fq_inp = FakeQuant()
    for blk in list(dec.a) + list(dec.b):
        assert isinstance(blk, RepDWBlock)
        blk.fq = nn.ModuleList([FakeQuant(), FakeQuant()])
    return dec


def enable_qat_f0(net):
    """The same for an F0Net (2026-11-01): its int8 chain was 15-20 c off the float net. Not its output: those ranges
    are set by the voiced pitch at export (k210_f0net.equalize), and no training removes the last rounding."""
    assert isinstance(net, F0Net) and all(isinstance(b, RepDWBlock) for b in net.blocks), 'QAT: RepDW F0Net only'
    net.fq_in = FakeQuant(net.inp.in_channels)
    net.fq_inp = FakeQuant()
    for blk in net.blocks:
        blk.fq = nn.ModuleList([FakeQuant(), FakeQuant()])
    return net


def make_block(ch, kind, act='leaky'):
    return ConvBlock(ch, act) if kind == 'dense' else RepDWBlock(ch, act)


# ---------------------------------------------------------------------------
# networks

class StyleProj(nn.Module):
    """Style vector -> additive phoneme-rate offset and constant frame-rate channels.
    Runs on the CPU once per utterance (docs/SPEC.md, Style presets)."""

    def __init__(self, phon_dim=192, frame_ch=STYLE_CH, film_f0=None, film_dur=None):
        super().__init__()
        self.mlp = nn.Sequential(nn.Linear(STYLE_DIM, 256), nn.ReLU())
        self.to_phon = nn.Linear(256, phon_dim)
        self.to_frame = nn.Linear(256, frame_ch)
        # FiLM heads: film_f0 = (blocks, ch) of F0Net (4 tensors per block), film_dur = (blocks, ch) of
        # PhonemeNet's duration branch (2 per block). Zero-init, so training starts at the identity.
        self.film_shape = {'f0': (film_f0, 4), 'dur': (film_dur, 2)}
        self.film = nn.ModuleDict()
        for k, (shape, per) in self.film_shape.items():
            if shape:
                self.film[k] = nn.Linear(256, shape[0] * per * shape[1])
                nn.init.zeros_(self.film[k].weight); nn.init.zeros_(self.film[k].bias)

    def films(self, style):
        """style [N, 256] -> {'f0': [per-block tuples], 'dur': [...]}: gamma = 1 + delta, beta."""
        h, out = self.mlp(style), {}
        for k, lin in self.film.items():
            (blocks, ch), per = self.film_shape[k]
            v = lin(h).view(-1, blocks, per, ch, 1)
            out[k] = [tuple(1 + v[:, b, i] if i % 2 == 0 else v[:, b, i] for i in range(per)) for b in range(blocks)]
        return out

    def forward(self, style):                       # [N, 256]
        h = self.mlp(style)
        return self.to_phon(h), self.to_frame(h)    # [N, phon_dim], [N, frame_ch]


def position_channels(tokens, frames, T):
    """Where each frame sits: [N, L] tokens + [N, L] frame counts -> [N, POS_CH, T]:
    position in its phoneme (0..1), log phoneme length / 3, position in its word and in its phrase (0..1).
    Words split on spaces and punctuation, phrases on punctuation. Computed on the CPU at runtime
    (from the predicted durations) and fed to F0Net as extra input channels."""
    out = torch.zeros(tokens.shape[0], POS_CH, T, device=frames.device)
    for i in range(tokens.shape[0]):
        f, tok = frames[i], tokens[i]
        n = int(f.sum())
        if n == 0:
            continue
        ph = torch.repeat_interleave(torch.arange(len(f), device=f.device), f)
        t = torch.arange(n, device=f.device, dtype=torch.float32)
        start = (torch.cumsum(f, 0) - f).float()
        out[i, 0, :n] = ((t - start[ph] + 0.5) / f[ph].float()).clamp(0, 1)
        out[i, 1, :n] = torch.log(f[ph].float()) / 3
        for c, sep in ((2, (tok >= 1) & (tok <= SPACE_TOKEN)), (3, (tok >= 1) & (tok < SPACE_TOKEN))):
            seg = torch.cumsum(sep.long(), 0) - sep.long()           # segment id; a separator closes its segment
            seg_f = seg[ph]                                          # per frame
            first = torch.zeros(int(seg.max()) + 1, device=f.device).scatter_reduce(0, seg_f, t, 'amin', include_self=False)
            last = torch.zeros(int(seg.max()) + 1, device=f.device).scatter_reduce(0, seg_f, t, 'amax', include_self=False)
            out[i, c, :n] = ((t - first[seg_f] + 0.5) / (last[seg_f] - first[seg_f] + 1)).clamp(0, 1)
    return out


def style_channels(frame_style, T):
    """[N, C] -> [N, C, T]: the constant input channels the accelerator sees."""
    return frame_style[:, :, None].expand(-1, -1, T)


class PhonemeNet(nn.Module):
    def __init__(self, dim=192, blocks=6, lstm=True, dur_dim=128, dur_blocks=3, dropout=0.0, noise_dim=0):
        super().__init__()
        self.dim = dim
        # per-utterance noise (adversarial training): CPU side only, the accelerator nets never see it
        self.noise = nn.Linear(noise_dim, dim) if noise_dim else None
        self.p = dropout                            # training-only regularization, no inference cost
        self.emb = nn.Embedding(N_TOKENS, dim)
        self.enc = nn.Sequential(*[ConvBlock(dim, 'relu') for _ in range(blocks)])
        self.lstm = nn.LSTM(dim, dim // 2, batch_first=True, bidirectional=True) if lstm else None
        self.dur_in = nn.Conv1d(dim, dur_dim, 1)
        self.dur = nn.Sequential(*[ConvBlock(dur_dim, 'relu') for _ in range(dur_blocks)])
        self.dur_out = nn.Conv1d(dur_dim, 1, 1)

    def forward(self, tokens, lengths=None, style_add=None, film=None, noise=None):   # [N, L] int64, [N, dim]
        e = self.emb(tokens)
        if self.noise is not None:
            z = noise if noise is not None else torch.randn(tokens.shape[0], self.noise.in_features, device=tokens.device)
            e = e + self.noise(z)[:, None, :]
        if style_add is not None:
            e = e + style_add[:, None, :]
        x = e.transpose(1, 2)
        for blk in self.enc:
            x = F.dropout(blk(x), self.p, self.training)
        if self.lstm is not None:
            h = x.transpose(1, 2)
            if lengths is not None:
                h = nn.utils.rnn.pack_padded_sequence(h, lengths.cpu(), batch_first=True, enforce_sorted=False)
                h = nn.utils.rnn.pad_packed_sequence(self.lstm(h)[0], batch_first=True, total_length=x.shape[-1])[0]
            else:
                h = self.lstm(h)[0]
            x = x + F.dropout(h.transpose(1, 2), self.p, self.training)
        d = F.dropout(self.dur_in(x), self.p, self.training)
        for i, blk in enumerate(self.dur):
            d = F.dropout(blk(d, film[i] if film else None), self.p, self.training)
        log_dur = self.dur_out(d).squeeze(1)
        return x, log_dur                           # [N, dim, L], [N, L]


class F0Net(nn.Module):
    """Aligned features -> (log-F0, voicing logit, energy) per frame. Accelerator."""

    def __init__(self, in_dim=192, ch=128, blocks=4, block='rep', style_ch=0, dropout=0.0, pos_ch=0):
        super().__init__()
        self.p = dropout
        self.inp = nn.Conv1d(in_dim + style_ch + pos_ch, ch, 1)
        self.blocks = nn.Sequential(*[make_block(ch, block) for _ in range(blocks)])
        self.out = nn.Conv1d(ch, F0_OUT, 1)
        self.fq_in = self.fq_inp = None           # enable_qat_f0

    def forward(self, aligned, film=None, hidden=False):
        z = F.dropout(aligned, self.p, self.training)
        x = self.inp(z if self.fq_in is None else self.fq_in(z))
        if self.fq_inp is not None:
            x = self.fq_inp(x)
        for i, blk in enumerate(self.blocks):
            x = blk(x, film[i] if film else None)
        return (self.out(x), x) if hidden else self.out(x)

    def fold_film(self, film):
        """After deploy(): bake one preset's FiLM into the blocks (one kmodel per preset)."""
        for blk, f in zip(self.blocks, film):
            blk.fold_film(f)

    def receptive_field(self):
        return 1 + 2 * len(self.blocks)


class DecoderNet(nn.Module):
    """Aligned features + smoothed F0/energy -> features. Accelerator; ends at the
    last int8 feature layer (the spectral projection is SpectralHead, on the CPU)."""

    def __init__(self, in_dim=192, ch=256, blocks=12, block='rep', updown=False, film=0, latent=0):
        super().__init__()
        self.inp = nn.Conv1d(in_dim + F0_OUT, ch, 1)
        half = blocks // 2
        self.a = nn.Sequential(*[make_block(ch, block) for _ in range(half)])
        self.down = nn.Conv1d(ch, ch, 3, stride=2, padding=1) if updown else None
        self.b = nn.Sequential(*[make_block(ch, block) for _ in range(blocks - half)])
        # film = hidden width: per-block FiLM (4 tensors per RepDW block) from the 256-d preset style, zero-init so a
        # fine-tune starts at the plain decoder. Folds into the blocks per preset (fold_film), like F0Net's.
        self.film = None
        if film:
            # latent > 0: a learned per-line voice latent (LineLatent) appended to the style (train_decoder --dec-latent)
            self.film = nn.Sequential(nn.Linear(STYLE_DIM + latent, film), nn.ReLU(), nn.Linear(film, blocks * 4 * ch))
            nn.init.zeros_(self.film[2].weight); nn.init.zeros_(self.film[2].bias)
        self.fq_in = self.fq_inp = None           # enable_qat

    def films(self, style):
        """style [N, 256] -> per-block (g1, b1, g2, b2), each [N, ch, 1]; style [N, S, T] (a per-frame contour
        appended, ContourLatent) -> each [N, ch, T]"""
        n_blk, ch = len(self.a) + len(self.b), self.inp.out_channels
        if style.dim() == 3:
            N, _, T = style.shape
            v = self.film(style.transpose(1, 2)).view(N, T, n_blk, 4, ch).permute(0, 2, 3, 4, 1)
        else:
            v = self.film(style).view(-1, n_blk, 4, ch, 1)
        return [tuple(1 + v[:, b, i] if i % 2 == 0 else v[:, b, i] for i in range(4)) for b in range(n_blk)]

    def forward(self, aligned, f0e, style=None):
        z = torch.cat([aligned, f0e], 1)
        x = self.inp(z if self.fq_in is None else self.fq_in(z))
        if self.fq_inp is not None:
            x = self.fq_inp(x)
        fl = self.films(style) if self.film is not None and style is not None else [None] * (len(self.a) + len(self.b))
        for blk, f in zip(self.a, fl[:len(self.a)]):
            x = blk(x, f)
        if self.down is not None:
            y = self.down(x)
            for blk, f in zip(self.b, fl[len(self.a):]):
                y = blk(y, f)
            return x + F.interpolate(y, scale_factor=2, mode='nearest')[..., :x.shape[-1]]
        for blk, f in zip(self.b, fl[len(self.a):]):
            x = blk(x, f)
        return x

    def fold_film(self, style):
        """After deploy(): bake one preset's FiLM into the blocks (one kmodel per preset)."""
        for blk, f in zip(list(self.a) + list(self.b), self.films(style)):
            blk.fold_film(f)
        self.film = None

    def receptive_field(self):
        if self.down is None:
            return 1 + 2 * (len(self.a) + len(self.b))
        return 1 + 2 * len(self.a) + 4 + 4 * len(self.b)


class RepVGGBlock(nn.Module):
    """Dense reparameterizable block (2026-10-26): every layer mixes all channels at every tap, the shape the
    tensor cores (and the KPU's dense 3x3) are built for. extra = side-input channels (the decoder's F0/energy,
    re-injected at every block like the teacher's AdaIN blocks) read by the convs but not by the identity branch.

    training: act(BN(conv_k3 z) + BN(conv_k1 z) + BN(x)),  z = cat(x, side)
    deployed: act(conv_k3' z)   (plain chain; the side channels are appended to each layer's input)
    norm: the pre-activation is instance-normalised over the whole line (masked) and re-scaled per channel before
    the activation, as the teacher's AdaIN blocks do; its output over a span shifts ~2.4 dB with the rest of the
    line (scratchpad teacher_crop.py, 2026-10-26), which no local decoder can see.
    """

    def __init__(self, ch, extra=0, act='leaky', norm=False):
        super().__init__()
        self.ch, self.extra = ch, extra
        self.norm = nn.Parameter(torch.stack([torch.ones(ch), torch.zeros(ch)])) if norm else None
        self.c3, self.c3_bn = nn.Conv1d(ch + extra, ch, 3, padding=1, bias=False), nn.BatchNorm1d(ch)
        self.c1, self.c1_bn = nn.Conv1d(ch + extra, ch, 1, bias=False), nn.BatchNorm1d(ch)
        self.id_bn = nn.BatchNorm1d(ch)
        self.act = nn.LeakyReLU(0.1) if act == 'leaky' else nn.ReLU()
        self.deployed = None                      # conv after reparameterize()

    def forward(self, x, side=None, mask=None):
        z = x if side is None else torch.cat([x, side], 1)
        if self.deployed is not None:
            a = self.deployed(z)
        else:
            a = self.c3_bn(self.c3(z)) + self.c1_bn(self.c1(z)) + self.id_bn(x)
        if self.norm is not None:
            a = masked_instance_norm(a, mask) * self.norm[0, :, None] + self.norm[1, :, None]
        return self.act(a)

    @torch.no_grad()
    def reparameterize(self):
        bn = RepDWBlock._bn
        s, c = bn(self.c3_bn); w = self.c3.weight * s[:, None, None]; b = c.clone()
        s, c = bn(self.c1_bn); w[:, :, 1] += self.c1.weight[:, :, 0] * s[:, None]; b += c
        s, c = bn(self.id_bn); w[torch.arange(self.ch), torch.arange(self.ch), 1] += s; b += c
        conv = nn.Conv1d(self.ch + self.extra, self.ch, 3, padding=1, bias=True).to(w.device)
        conv.weight.copy_(w); conv.bias.copy_(b)
        self.deployed = conv
        for name in ('c3', 'c3_bn', 'c1', 'c1_bn', 'id_bn'):
            delattr(self, name)


def masked_instance_norm(x, mask=None, eps=1e-5):
    """x [N, C, T] -> per-channel zero mean, unit variance over each line's valid frames (mask [N, 1, T], 1 = valid;
    None = all valid). fp32 statistics."""
    xf = x.float()
    if mask is None:
        mu, var = xf.mean(-1, keepdim=True), xf.var(-1, unbiased=False, keepdim=True)
    else:
        m = mask.float(); n = m.sum(-1, keepdim=True).clamp(min=1)
        mu = (xf * m).sum(-1, keepdim=True) / n
        var = (((xf - mu) * m) ** 2).sum(-1, keepdim=True) / n
    return ((xf - mu) * torch.rsqrt(var + eps)).to(x.dtype)


class DenseDecoderNet(nn.Module):
    """Shallow-wide alternative to DecoderNet (same call): 1x1 input projection -> RepVGG blocks, F0/energy
    re-injected at every block. K210 shape 384 x 6 (~2.7M, about DecoderNet 384x16's size); the Pi can go wider."""

    def __init__(self, in_dim=192, ch=384, blocks=6, reinject=True, norm=False):
        super().__init__()
        self.reinject, self.line_norm = reinject, norm
        self.inp = nn.Conv1d(in_dim + F0_OUT, ch, 1)
        self.blocks = nn.ModuleList(RepVGGBlock(ch, F0_OUT if reinject else 0, norm=norm) for _ in range(blocks))
        self.film = None

    def forward(self, aligned, f0e, style=None, mask=None):
        """With norm, the input must be whole lines (training crops the output, see train_decoder); mask [N, 1, T]
        marks each padded line's valid frames."""
        x = self.inp(torch.cat([aligned, f0e], 1))
        side = f0e.to(x.dtype) if self.reinject else None
        for blk in [None] + list(self.blocks):
            if blk is not None:
                x = blk(x, side, mask)
            if mask is not None:
                x = x * mask.to(x.dtype)          # padding stays zero, like a lone line's conv padding
        return x

    def receptive_field(self):
        return 1 + 2 * len(self.blocks)


def make_decoder(cfg):
    """Decoder from a stage-2 config (train_decoder args): DecoderNet unless dec_kind says otherwise."""
    if cfg.get('dec_kind', 'repdw') == 'dense':
        return DenseDecoderNet(ch=cfg['ch'], blocks=cfg['blocks'], reinject=not cfg.get('no_reinject', False),
                               norm=cfg.get('dec_norm', False))
    dec = DecoderNet(ch=cfg['ch'], blocks=cfg['blocks'], film=cfg.get('dec_film', 0), latent=cfg.get('dec_latent', 0))
    return enable_qat(dec) if cfg.get('qat') else dec


class LineLatent(nn.Module):
    """A learned per-line voice latent (2026-11-11): the whole target line's log-mel -> two convs -> mean over time ->
    `dim` numbers in [-1, 1]. Pooled over the whole line and squeezed to a few numbers so it carries the voice
    (processing, timbre) and not the content; the decoder reads it through its FiLM next to the preset style.
    At run time the latent is a constant per voice (the mean over a group of lines), folded into the blocks."""

    def __init__(self, dim=8, sr=24000, n_mels=80, ch=128):
        super().__init__()
        import torchaudio
        self.mel = torchaudio.transforms.MelSpectrogram(sr, n_fft=1024, hop_length=256, n_mels=n_mels)
        self.net = nn.Sequential(nn.Conv1d(n_mels, ch, 5, padding=2), nn.ReLU(), nn.Conv1d(ch, ch, 5, padding=2), nn.ReLU())
        self.out = nn.Linear(ch, dim)

    def forward(self, wav):                          # one line [T] float -> [dim]
        m = torch.log(self.mel(wav[None]) + 1e-5)    # [1, n_mels, frames]
        return torch.tanh(self.out(self.net(m).mean(-1)))[0]


class ContourLatent(nn.Module):
    """A learned voice contour (2026-11-12): like LineLatent, but kept over time at a low rate. The target line's log-mel
    -> two convs -> average-pooled over `pool` frames (24 = 256 ms, ~4 per second) -> `dim` numbers in [-1, 1] per
    pooled step -> linearly interpolated back to the decoder's frames. Few numbers at a slow rate, so it can carry the
    tone moving across the line (her resonances shifting) but not the phonemes. Read through the decoder FiLM per frame."""

    def __init__(self, dim=4, pool=24, sr=24000, n_mels=80, ch=128):
        super().__init__()
        import torchaudio
        self.pool = pool
        self.mel = torchaudio.transforms.MelSpectrogram(sr, n_fft=1024, hop_length=256, n_mels=n_mels)
        self.net = nn.Sequential(nn.Conv1d(n_mels, ch, 5, padding=2), nn.ReLU(), nn.Conv1d(ch, ch, 5, padding=2), nn.ReLU())
        self.out = nn.Conv1d(ch, dim, 1)

    def forward(self, wav, T):                       # one line [samples] float, decoder frames T -> [dim, T]
        m = torch.log(self.mel(wav[None]) + 1e-5)    # [1, n_mels, frames]
        h = F.avg_pool1d(self.net(m), self.pool, self.pool, ceil_mode=True)
        z = torch.tanh(self.out(h))                  # [1, dim, steps]
        if z.shape[-1] == 1:
            return z[0].expand(-1, T)
        return F.interpolate(z, size=T, mode='linear', align_corners=True)[0]


class SpectralHead(nn.Module):
    """Float 1x1 projection to log-magnitude + raw (cos, sin) pairs. CPU, never int8.
    hn_sr > 0: harmonic-plus-noise head (hn_glue): the (cos, sin) pair is a phase correction on top of an
    F0-driven harmonic source, plus a per-bin aperiodicity gate logit."""

    def __init__(self, ch=256, bins=N_BINS, hn_sr=0, micro=False, micro_noise=0, up=1, rank=0):
        super().__init__()
        self.bins, self.hn_sr = bins, hn_sr
        # rank > 0 (2026-10-29): the projection factored through `rank` channels (down, no bias, then proj), for the
        # K210 CPU: 384 -> 128 -> 1028 is 0.46x the MACs and weights. Activation-aware init: init_lowrank.
        self.down = nn.Conv1d(ch, rank, 1, bias=False) if rank else None
        self.proj = nn.Conv1d(rank or ch, bins * (4 if hn_sr else 3), 1)
        # up > 1 (2026-10-27): the head runs at up x the decoder's frame rate, so the iSTFT overlap-adds at hop / up
        # (75% overlap at up=2). At 50% the per-frame phase disagreements of the HN glue smeared energy into the gaps
        # between low harmonics (the user's "chorus" / metallic low sizzle); the hop-256 head merely interpolated x2
        # already took the 1st-4th harmonic valleys from 21.9 to 28.4 dB (teacher 24.7). Features are interpolated
        # linearly, then a depthwise 3-tap conv (identity at init) lets the new mid-frames differ.
        assert up == 1 or not micro, 'head up-sampling with microprosody is not implemented'
        self.up = up
        self.up_dw = None
        if up > 1:
            self.up_dw = nn.Conv1d(ch, ch, 3, padding=1, groups=ch)
            with torch.no_grad():
                self.up_dw.weight.zero_(); self.up_dw.weight[:, 0, 1] = 1.0; self.up_dw.bias.zero_()
        # microprosody (2026-10-24): the teacher's decoder adds its own ~20 c of structured pitch wobble (consonant
        # transitions, vowel-intrinsic pitch) on top of its F0 input; F0Net's contour is smooth, and an HN decoder fed
        # it was gritty (announcer +0.87 dB) while the same decoder fed the target's measured pitch was clean
        # (-0.23); borrowed wobble of the right size but the wrong shape was worse (+1.02). So the decoder predicts
        # the correction itself: one extra channel, zero-initialised, a log-F0 offset of at most MICRO_MAX applied to
        # the harmonic source (synth); trained against measured-minus-contour pitch (train_decoder --micro).
        # micro_noise > 0: a stochastic jitter generator instead (2026-10-24). Her wobble is random with a structured
        # distribution and, as the user heard, more sinusoidal than noisy: a damped ~6-7 Hz tremor (lag-64 ms
        # autocorrelation -0.27, spectrum peak 5.9 Hz, 28 c rms on loud frames). So the base is that resonant process
        # (AR(8) fitted to her autocorrelation, TREMOR_AR), and two zero-initialised channels from the decoder features
        # plus micro_noise noise channels set its local gain and add a small residual: step 0 is the fixed recipe,
        # the waveform discriminators refine it (train_decoder --micro-gan). ~2k MACs/frame plus an 8-tap recursion.
        self.micro_noise = micro_noise
        self.micro = (nn.Conv1d(ch + micro_noise, 2, 5, padding=2) if micro_noise else nn.Conv1d(ch, 1, 1)) if micro else None
        if micro:
            nn.init.zeros_(self.micro.weight); nn.init.zeros_(self.micro.bias)
        self.last_delta, self.gen = None, None        # gen: a torch.Generator for reproducible jitter at eval

    def forward(self, feats):
        if self.up > 1:
            feats = self.up_dw(upsample_frames(feats, self.up))
        out = self.proj(feats if self.down is None else self.down(feats))
        if self.micro is None:
            return out
        if not self.micro_noise:
            return torch.cat([out, self.micro(feats)], 1)
        N, _, T = feats.shape
        z = torch.randn(N, self.micro_noise + 1, T + 64, device=feats.device, dtype=torch.float32, generator=self.gen)
        g, r = self.micro(torch.cat([feats, z[:, 1:, 64:].to(feats.dtype)], 1)).float().chunk(2, 1)
        base = tremor(z[:, :1], T)                                    # [N, 1, T], unit rms
        # on a leash: an unbounded gain ran away (jitter 22 -> 84 c in 1k steps, the discriminator winning); the gain
        # stays within 1/2x..2x her tremor (exactly 1x at init), the residual within +-JITTER_RES
        delta = TREMOR_RMS * base * torch.pow(2.0, torch.tanh(g)) + JITTER_RES * torch.tanh(r)
        return torch.cat([out, delta.to(out.dtype)], 1)              # already a log-F0 offset (synth: no tanh)

    @torch.no_grad()
    def init_lowrank(self, sd, feats):
        """Start a rank-r head from a full head's state `sd`: the best rank-r map on the outputs for `feats`
        [ch, N] (the full head's projection inputs, i.e. after up_dw): W ~= U_r (U_r^T W) with U from the SVD of
        W C^(1/2), C the feature covariance; the bias absorbs the dropped part at the feature mean."""
        r = self.down.out_channels
        W = sd['proj.weight'][:, :, 0].double().to(feats.device)
        X = feats.double(); mu = X.mean(1)
        ev, Q = torch.linalg.eigh(torch.cov(X, correction=0))
        U = torch.linalg.svd(W @ (Q * ev.clamp(min=1e-12).sqrt()), full_matrices=False)[0][:, :r]
        D = U.T @ W
        self.down.weight.copy_(D[:, :, None].to(self.down.weight))
        self.proj.weight.copy_(U[:, :, None].to(self.proj.weight))
        self.proj.bias.copy_((sd['proj.bias'].double().to(W.device) + (W - U @ D) @ mu).to(self.proj.bias))
        for k, v in sd.items():
            if not k.startswith('proj.'):
                self.state_dict()[k].copy_(v)

    @torch.no_grad()
    def load_plain(self, sd, gate_bias=-2.0):
        """Start an hn head from a plain head's state: log-magnitude rows copied, phase correction = identity
        (cos 1, sin 0), gate at sigmoid(gate_bias) aperiodicity."""
        b = self.bins
        w, bias = self.proj.weight, self.proj.bias
        w.zero_(); bias.zero_()
        w[:b] = sd['proj.weight'][:b]; bias[:b] = sd['proj.bias'][:b]
        bias[b:2 * b] = 1.0
        bias[3 * b:] = gate_bias


# ---------------------------------------------------------------------------
# CPU glue (float); differentiable, so it sits in the QAT training graph too

def length_regulate(feats, frames):
    """Repeat each phoneme's features by its integer frame count (one utterance)."""
    return torch.repeat_interleave(feats, frames, dim=-1)


def frames_from_teacher(dur, src_frame_sec=600 / 24000, dst_frame_sec=256 / 24000):
    """Teacher durations (25 ms frames) -> integer student frames by cumulative
    rounding, so rounding error never accumulates along the utterance."""
    t = torch.cumsum(dur.double() * (src_frame_sec / dst_frame_sec), -1)
    edges = torch.round(t).long()
    return torch.diff(edges, prepend=torch.zeros_like(edges[..., :1]))


def smooth_f0(f0e, taps=7, voicing_taps=5):
    """CPU float stage between F0Net and DecoderNet (docs/SPEC.md, int8 output strategy).
    log-F0 (channel 0): a Hann FIR low-pass; int8 log-F0 steps are ~16 cents, and the
    raw prediction jitters frame to frame (audible as a wavery twang; 7 taps fixed it
    by ear). Voicing (channel 1, a logit): a short moving average of the probability,
    so single-frame flips don't toggle the source. Energy passes through."""
    w = torch.hann_window(taps + 2, periodic=False, dtype=f0e.dtype, device=f0e.device)[1:-1]
    w = (w / w.sum()).view(1, 1, -1)
    lf0 = F.conv1d(F.pad(f0e[:, :1], (taps // 2, taps // 2), mode='replicate'), w)
    v = torch.sigmoid(f0e[:, 1:2])
    v = F.avg_pool1d(F.pad(v, (voicing_taps // 2, voicing_taps // 2), mode='replicate'), voicing_taps, 1)
    v = torch.logit(v.clamp(1e-4, 1 - 1e-4))
    return torch.cat([lf0, v, f0e[:, 2:]], 1)


def decoder_f0e(raw, cents=0.0, vthr=0.0):
    """F0Net output -> DecoderNet input at runtime, prepared the way stage 2 trained on the teacher's
    (train_decoder.teacher_f0e): voicing as a hard +-4 logit, log-F0 interpolated across unvoiced frames
    (F0Net's own values there are meaningless), then smooth_f0. Fed F0Net's soft voicing directly, the
    decoder made voiced speech breathy (mel L1 vs the teacher 2.09 -> 1.92 with this, teacher durations,
    2026-10-22). `cents`: a pitch offset: the 384x16 decoder renders ~30 cents flat even from the teacher's
    own F0, ~45 from F0Net's (pyin on renders, 24 eval lines); a stopgap until stage 3.
    `vthr`: voicing logit threshold. F0Net's voicing sags but stays just above 0 through the unvoiced consonant
    after a word (39.5% of those frames called voiced at 0; 16% at 1.5, overall error unchanged), and the decoder,
    told "voiced" with a diving pitch and low energy, makes a ~25 dB gap, then rings when voicing snaps back
    (user, 2026-10-24: "a clear gap and then ringing pattern on the shifts")."""
    x = raw.detach().float().cpu().numpy()
    out = np.empty_like(x)
    for i, r in enumerate(x):
        v = r[1] > vthr
        t = np.arange(len(v))
        out[i, 0] = (np.interp(t, t[v], r[0][v]) if v.any() else r[0]) + cents * np.log(2) / 1200
        out[i, 1] = np.where(v, 4.0, -4.0)
        out[i, 2:] = r[2:]
    return smooth_f0(torch.from_numpy(out).to(raw.device))


def istft_glue(head, hop, bins=N_BINS, length=None):
    logmag, cos, sin = head.split(bins, dim=1)
    norm = torch.sqrt(cos ** 2 + sin ** 2).clamp(min=1e-6)
    spec = torch.exp(logmag.clamp(max=8)) * torch.complex(cos / norm, sin / norm)
    if bins != N_BINS:     # fewer bins on the K210 if the float head is too slow: zero-fill the top
        spec = F.pad(spec, (0, 0, 0, N_BINS - bins))
    return torch.istft(spec, N_FFT, hop_length=hop, window=torch.hann_window(N_FFT, device=head.device), length=length)


def harmonic_source(f0e, hop, sr, length, f0_floor=50.0):
    """Decoder F0 input [N, 3, T] (log-F0, voicing logit, energy) -> band-limited harmonic excitation [N, length]:
    every harmonic of F0 below 0.95 Nyquist at unit amplitude, times voicing; StyleTTS2's decoders get the same
    kind of source (SineGen). Closed form sum_{k=1..K} sin(k phi) = sin(K phi/2) sin((K+1) phi/2) / sin(phi/2),
    3 sines per sample. Sample n sits at frame position n / hop (istft's centred frames). Differentiable in f0e (the
    jitter generator's gradient comes through here); every other caller passes data."""
    T = f0e.shape[-1]
    n = (T - 1) * hop + 1
    f0 = F.interpolate(torch.exp(f0e[:, :1].double()).clamp(min=f0_floor), size=n, mode='linear', align_corners=True)[:, 0]
    v = F.interpolate(torch.sigmoid(f0e[:, 1:2].double()), size=n, mode='linear', align_corners=True)[:, 0]
    phi = torch.remainder(2 * math.pi * torch.cumsum(f0 / sr, -1), 2 * math.pi)
    K = torch.floor(0.95 * sr / 2 / f0).clamp(min=1)
    den = torch.sin(phi / 2)
    ok = den.abs() > 1e-6
    e = torch.where(ok, torch.sin(K * phi / 2) * torch.sin((K + 1) * phi / 2) / torch.where(ok, den, 1.0), 0.0)
    e = (e * v).float()
    length = n - 1 if length is None else length
    return F.pad(e, (0, max(0, length - n)))[:, :length]


MICRO_MAX = 0.06        # log-F0: about +-100 cents of microprosody
TREMOR_AR = (0.6196, -0.0128, -0.1151, -0.0523, -0.0515, -0.0341, -0.0255, -0.0647)    # her loud-frame wobble, AR(8)
TREMOR_RMS = 28 * math.log(2) / 1200
JITTER_RES = 20 * math.log(2) / 1200


def tremor(e, T):
    """[N, 1, T + warm-up] white noise -> [N, 1, T] her resonant tremor process, unit rms (AR(8), warm-up discarded)"""
    a = TREMOR_AR
    x = [torch.zeros_like(e[..., 0]) for _ in range(len(a))]
    out = []
    for t in range(e.shape[-1]):
        xt = e[..., t] + sum(a[k] * x[-1 - k] for k in range(len(a)))
        x.append(xt); x = x[-len(a):]
        out.append(xt)
    y = torch.stack(out, -1)[..., -T:]
    return y / 1.316                    # the stationary rms of the process for unit innovations (simulated)


def upsample_frames(x, up):
    """[N, C, T] frame sequence -> [N, C, up (T - 1) + 1]: frame centres kept, linear in between (istft's centred
    frames at hop / up then span the same samples as T frames at hop)."""
    return x if up == 1 else F.interpolate(x, size=up * (x.shape[-1] - 1) + 1, mode='linear', align_corners=True)


def hn_glue(head, f0e, hop, sr, bins=N_BINS, length=None, generator=None):
    """Harmonic-plus-noise iSTFT. Per bin: magnitude M, phase correction r (unit), aperiodicity a = sigmoid(gate);
    source S = STFT of harmonic_source on the same frames, presence c = |S| / (|S| + 1) (about 0 in unvoiced frames
    and far from every harmonic). Harmonic share h = (1 - a) c;
        Y = M (sqrt(h) r S/|S| + sqrt(1 - h) u),  u = random unit phasors (fresh noise phase per bin and frame).
    Unvoiced frames come out as pure noise at magnitude M; voiced harmonics keep the source's frame-to-frame phase
    coherence instead of the head inventing it."""
    logmag, cos, sin, gate = head.split(bins, dim=1)
    T = head.shape[-1]
    win = torch.hann_window(N_FFT, device=head.device)
    e = harmonic_source(f0e, hop, sr, (T - 1) * hop)
    S = torch.stft(e, N_FFT, hop_length=hop, window=win, return_complex=True)[:, :bins, :T]
    mag = S.abs()
    c = mag / (mag + 1.0)
    h = ((1 - torch.sigmoid(gate)) * c).clamp(1e-4, 1 - 1e-4)
    norm = torch.sqrt(cos ** 2 + sin ** 2).clamp(min=1e-6)
    r = torch.complex(cos / norm, sin / norm)
    ph = torch.rand(head.shape[0], bins, T, device=head.device, generator=generator) * (2 * math.pi)
    u = torch.complex(torch.cos(ph), torch.sin(ph))
    spec = torch.exp(logmag.clamp(max=8)) * (torch.sqrt(h) * r * S / mag.clamp(min=1e-6) + torch.sqrt(1 - h) * u)
    if bins != N_BINS:
        spec = F.pad(spec, (0, 0, 0, N_BINS - bins))
    return torch.istft(spec, N_FFT, hop_length=hop, window=win, length=length)


class Student(nn.Module):
    """The whole pipeline for training and evaluation; export takes its parts."""

    def __init__(self, block='rep', dec_blocks=12, dec_ch=256, updown=False, hop=256):
        super().__init__()
        self.hop = hop
        self.phoneme = PhonemeNet()
        self.f0 = F0Net(block=block)
        self.decoder = DecoderNet(ch=dec_ch, blocks=dec_blocks, block=block, updown=updown)
        self.head = SpectralHead(ch=dec_ch)


# ---------------------------------------------------------------------------
# export helpers

def _fold(conv: nn.Conv1d, bn: nn.BatchNorm1d) -> nn.Conv1d:
    scale = bn.weight / torch.sqrt(bn.running_var + bn.eps)
    new = nn.Conv1d(conv.in_channels, conv.out_channels, conv.kernel_size[0], padding=conv.padding[0],
                    groups=conv.groups, bias=True)
    new.weight.data = conv.weight.data * scale[:, None, None]
    new.bias.data = bn.bias.data - bn.running_mean * scale
    return new


@torch.no_grad()
def deploy(model: nn.Module) -> nn.Module:
    """Fold batch norm into dense blocks and reparameterize RepDW blocks (eval stats)."""
    model.eval()
    for m in model.modules():
        if isinstance(m, (RepDWBlock, RepVGGBlock)) and m.deployed is None:
            m.reparameterize()
        elif isinstance(m, ConvBlock) and isinstance(m.bn, nn.BatchNorm1d):
            m.conv, m.bn = _fold(m.conv, m.bn), nn.Identity()
    return model


class Conv1dAs2d(nn.Module):
    """A Conv1d run as Conv2d on [N, C, 1, T] with a 3x3 (or 1x1) kernel whose other
    rows are zero, for accelerators that only take square kernels."""

    def __init__(self, conv: nn.Conv1d):
        super().__init__()
        k = conv.kernel_size[0]
        self.conv = nn.Conv2d(conv.in_channels, conv.out_channels, (k, k), stride=(1, conv.stride[0]),
                              padding=(k // 2, conv.padding[0]), groups=conv.groups, bias=conv.bias is not None)
        w = torch.zeros_like(self.conv.weight)
        w[:, :, k // 2, :] = conv.weight.data
        self.conv.weight.data = w
        if conv.bias is not None:
            self.conv.bias.data = conv.bias.data

    def forward(self, x):
        return self.conv(x)


def to_k210_layout(model: nn.Module) -> nn.Module:
    for name, m in list(model.named_children()):
        if isinstance(m, nn.Conv1d):
            setattr(model, name, Conv1dAs2d(m))
        else:
            to_k210_layout(m)
    return model
