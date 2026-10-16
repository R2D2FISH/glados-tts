"""Waveform discriminators and losses for stage 2 (docs/SPEC.md, Training stages): multi-period
(HiFi-GAN) and multi-resolution spectrogram (UnivNet / Vocos) discriminators, least-squares GAN,
feature matching, mel L1. Training only, so their size is unconstrained.
"""
import torch
import torch.nn as nn
import torch.nn.functional as F
import torchaudio
from torch.nn.utils.parametrizations import weight_norm


class PeriodD(nn.Module):
    def __init__(self, period):
        super().__init__()
        self.period = period
        ch = [1, 32, 128, 512, 1024, 1024]
        self.convs = nn.ModuleList(
            weight_norm(nn.Conv2d(ch[i], ch[i + 1], (5, 1), (3 if i < 4 else 1, 1), padding=(2, 0))) for i in range(5))
        self.post = weight_norm(nn.Conv2d(1024, 1, (3, 1), padding=(1, 0)))

    def forward(self, x):                                  # [N, 1, S]
        n, c, s = x.shape
        if s % self.period:
            x = F.pad(x, (0, self.period - s % self.period), mode='reflect')
        x = x.view(n, c, -1, self.period)
        feats = []
        for conv in self.convs:
            x = F.leaky_relu(conv(x), 0.1)
            feats.append(x)
        x = self.post(x)
        feats.append(x)
        return x.flatten(1), feats


class ResolutionD(nn.Module):
    def __init__(self, n_fft, hop, win):
        super().__init__()
        self.n_fft, self.hop, self.win = n_fft, hop, win
        self.register_buffer('window', torch.hann_window(win), persistent=False)
        self.convs = nn.ModuleList([
            weight_norm(nn.Conv2d(1, 32, (3, 9), padding=(1, 4))),
            weight_norm(nn.Conv2d(32, 32, (3, 9), (1, 2), padding=(1, 4))),
            weight_norm(nn.Conv2d(32, 32, (3, 9), (1, 2), padding=(1, 4))),
            weight_norm(nn.Conv2d(32, 32, (3, 9), (1, 2), padding=(1, 4))),
            weight_norm(nn.Conv2d(32, 32, (3, 3), padding=(1, 1))),
        ])
        self.post = weight_norm(nn.Conv2d(32, 1, (3, 3), padding=(1, 1)))

    def forward(self, x):
        with torch.autocast('cuda', enabled=False):
            spec = torch.stft(x.squeeze(1).float(), self.n_fft, self.hop, self.win, self.window, return_complex=True)
            x = spec.abs().clamp(min=1e-5).log().transpose(1, 2).unsqueeze(1)   # [N, 1, T, F]
        feats = []
        for conv in self.convs:
            x = F.leaky_relu(conv(x), 0.1)
            feats.append(x)
        x = self.post(x)
        feats.append(x)
        return x.flatten(1), feats


class Discriminators(nn.Module):
    def __init__(self, periods=(2, 3, 5, 7, 11), resolutions=((512, 128, 512), (1024, 256, 1024), (256, 64, 256))):
        super().__init__()
        self.ds = nn.ModuleList([PeriodD(p) for p in periods] + [ResolutionD(*r) for r in resolutions])

    def forward(self, x):
        with torch.autocast('cuda', dtype=torch.bfloat16):
            outs = [d(x) for d in self.ds]
        return [(o.float(), [f.float() for f in fs]) for o, fs in outs]


def d_loss(real, fake):
    return sum(torch.mean((1 - r[0]) ** 2) + torch.mean(f[0] ** 2) for r, f in zip(real, fake))


def g_loss(fake):
    return sum(torch.mean((1 - f[0]) ** 2) for f in fake)


def fm_loss(real, fake):
    return sum(F.l1_loss(f, r.detach()) for (_, rf), (_, ff) in zip(real, fake) for r, f in zip(rf, ff))


class MelLoss(nn.Module):
    """L1 on log-mel spectrograms at a few resolutions (sum of means)."""

    def __init__(self, sr, res=((512, 128, 64), (1024, 256, 100), (2048, 512, 128))):
        super().__init__()
        self.mels = nn.ModuleList(torchaudio.transforms.MelSpectrogram(sr, n_fft=n, hop_length=h, n_mels=m, power=1.0)
                                  for n, h, m in res)

    def forward(self, y, x):
        return sum(F.l1_loss(m(y).clamp(min=1e-5).log(), m(x).clamp(min=1e-5).log()) for m in self.mels)
