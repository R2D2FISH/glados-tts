"""Compact StyleTTS-shaped student (docs/student-spec.md), K210-legal by construction.

Two exported networks with the length regulator between them on the CPU:

  PhonemeNet  phonemes -> text encoder -> (encoder features, log-durations)
              phoneme rate; may use a small BiLSTM (CPU on the K210)
  FrameNet    aligned features -> F0/energy predictor -> decoder -> head
              frame rate; only conv k1/k3 + BN + (Leaky)ReLU + add + concat
              (+ an optional stride-2 down / nearest-up pair)

The head emits 257 log-magnitudes and 257 raw (cos, sin) pairs; normalizing the
pair (sqrt/div) and the iSTFT happen outside the network, in istft_glue().
Batch norm is folded into the convs at export. With layout='k210' every Conv1d
is exported as a Conv2d on an [N, C, 1, T] image (3x3 kernel, only the middle
row non-zero), since the KPU takes 1x1 and 3x3 kernels only.
"""
import torch
import torch.nn as nn
import torch.nn.functional as F

N_TOKENS = 178        # StyleTTS2's symbol table (text_utils.py)
N_FFT, N_BINS = 512, 257


class ConvBlock(nn.Module):
    """x + act(bn(conv_k3(x))): the only frame-rate building block."""

    def __init__(self, ch, act='leaky'):
        super().__init__()
        self.conv = nn.Conv1d(ch, ch, 3, padding=1, bias=False)
        self.bn = nn.BatchNorm1d(ch)
        self.act = nn.LeakyReLU(0.1) if act == 'leaky' else nn.ReLU()

    def forward(self, x):
        return x + self.act(self.bn(self.conv(x)))


class DWBlock(nn.Module):
    """Depthwise-separable variant: depthwise k3 + BN + act, pointwise 1x1 + BN + act.
    ~1/3 the weights of a dense k3 block (and ~1/9 in the K210 3x3 layout, where
    only the tiny depthwise kernel pays for the zero rows). residual=False gives the
    plain chain a RepVGG/MobileOne-style reparameterization exports, with no adds."""

    def __init__(self, ch, act='leaky', residual=True):
        super().__init__()
        self.dw = nn.Conv1d(ch, ch, 3, padding=1, groups=ch, bias=False)
        self.bn1 = nn.BatchNorm1d(ch)
        self.pw = nn.Conv1d(ch, ch, 1, bias=False)
        self.bn2 = nn.BatchNorm1d(ch)
        self.act = nn.LeakyReLU(0.1) if act == 'leaky' else nn.ReLU()
        self.residual = residual

    def forward(self, x):
        y = self.act(self.bn2(self.pw(self.act(self.bn1(self.dw(x))))))
        return x + y if self.residual else y


def make_block(ch, kind='dense', act='leaky', residual=True):
    return ConvBlock(ch, act) if kind == 'dense' else DWBlock(ch, act, residual)


class PhonemeNet(nn.Module):
    def __init__(self, dim=192, blocks=6, lstm=True, dur_dim=128, dur_blocks=3):
        super().__init__()
        self.emb = nn.Embedding(N_TOKENS, dim)
        self.enc = nn.Sequential(*[ConvBlock(dim, 'relu') for _ in range(blocks)])
        self.lstm = nn.LSTM(dim, dim // 2, batch_first=True, bidirectional=True) if lstm else None
        self.dur_in = nn.Conv1d(dim, dur_dim, 1)
        self.dur = nn.Sequential(*[ConvBlock(dur_dim, 'relu') for _ in range(dur_blocks)])
        self.dur_out = nn.Conv1d(dur_dim, 1, 1)

    def forward(self, tokens):                      # [N, L] int64
        x = self.enc(self.emb(tokens).transpose(1, 2))
        if self.lstm is not None:
            x = x + self.lstm(x.transpose(1, 2))[0].transpose(1, 2)
        log_dur = self.dur_out(self.dur(self.dur_in(x))).squeeze(1)
        return x, log_dur                           # [N, dim, L], [N, L]


class FrameNet(nn.Module):
    def __init__(self, in_dim=192, f0_dim=128, f0_blocks=4, dec_dim=256, dec_blocks=12, updown=False,
                 block='dense', residual=True):
        super().__init__()
        mk = lambda ch: make_block(ch, block, 'leaky', residual)
        self.f0_in = nn.Conv1d(in_dim, f0_dim, 1)
        self.f0 = nn.Sequential(*[mk(f0_dim) for _ in range(f0_blocks)])
        self.f0_out = nn.Conv1d(f0_dim, 3, 1)       # log-F0, voicing logit, energy
        self.dec_in = nn.Conv1d(in_dim + 3, dec_dim, 1)
        half = dec_blocks // 2
        self.dec_a = nn.Sequential(*[mk(dec_dim) for _ in range(half)])
        self.down = nn.Conv1d(dec_dim, dec_dim, 3, stride=2, padding=1) if updown else None
        self.dec_b = nn.Sequential(*[mk(dec_dim) for _ in range(dec_blocks - half)])
        self.head = nn.Conv1d(dec_dim, N_BINS * 3, 1)   # log-mag, cos, sin

    def forward(self, aligned):                     # [N, in_dim, T]
        f0e = self.f0_out(self.f0(self.f0_in(aligned)))
        x = self.dec_a(self.dec_in(torch.cat([aligned, f0e], 1)))
        if self.down is not None:
            x = x + F.interpolate(self.dec_b(self.down(x)), scale_factor=2, mode='nearest')[..., :x.shape[-1]]
        else:
            x = self.dec_b(x)
        return f0e, self.head(x)                    # [N, 3, T], [N, 771, T]

    def receptive_field(self) -> int:
        """Frames each output sees: every k3 conv adds 2 (4 after a stride-2 down)."""
        n_a = len(self.dec_a) + len(self.f0)        # the F0 path feeds the decoder input
        if self.down is None:
            return 1 + 2 * (n_a + len(self.dec_b))
        return 1 + 2 * n_a + 2 * 2 + 4 * len(self.dec_b)


def length_regulate(feats, log_dur, min_dur=1):
    """CPU glue: repeat each phoneme's features round(exp(log_dur)) frames."""
    dur = torch.clamp(torch.round(torch.exp(log_dur)), min=min_dur).long()
    return torch.repeat_interleave(feats, dur[0], dim=-1), dur


def istft_glue(head, hop):
    """CPU / FFT-unit glue: normalize the phase pair, then iSTFT + overlap-add."""
    logmag, cos, sin = head.split(N_BINS, dim=1)
    norm = torch.sqrt(cos ** 2 + sin ** 2).clamp(min=1e-6)
    spec = torch.exp(logmag.clamp(max=8)) * torch.complex(cos / norm, sin / norm)
    return torch.istft(spec, N_FFT, hop_length=hop, window=torch.hann_window(N_FFT))


# ---------------------------------------------------------------------------
# export helpers

def _fold(conv: nn.Conv1d, bn: nn.BatchNorm1d) -> nn.Conv1d:
    scale = bn.weight / torch.sqrt(bn.running_var + bn.eps)
    new = nn.Conv1d(conv.in_channels, conv.out_channels, conv.kernel_size[0], padding=conv.padding[0],
                    groups=conv.groups, bias=True)
    new.weight.data = conv.weight.data * scale[:, None, None]
    new.bias.data = bn.bias.data - bn.running_mean * scale
    return new


def fold_bn(model: nn.Module) -> nn.Module:
    """Fold every block's batch norm into its conv (eval statistics)."""
    for m in model.modules():
        if isinstance(m, DWBlock) and isinstance(m.bn1, nn.BatchNorm1d):
            m.dw, m.bn1 = _fold(m.dw, m.bn1), nn.Identity()
            m.pw, m.bn2 = _fold(m.pw, m.bn2), nn.Identity()
    for m in model.modules():
        if isinstance(m, ConvBlock) and isinstance(m.bn, nn.BatchNorm1d):
            w, bn = m.conv.weight, m.bn
            scale = bn.weight / torch.sqrt(bn.running_var + bn.eps)
            conv = nn.Conv1d(w.shape[1], w.shape[0], 3, padding=1, bias=True)
            conv.weight.data = w.data * scale[:, None, None]
            conv.bias.data = bn.bias.data - bn.running_mean * scale
            m.conv, m.bn = conv, nn.Identity()
    return model


class Conv1dAs2d(nn.Module):
    """A Conv1d run as Conv2d on [N, C, 1, T] with a 3x3 (or 1x1) kernel whose
    other rows are zero, for accelerators that only take square kernels."""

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
