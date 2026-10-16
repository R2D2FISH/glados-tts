"""Adversarial prosody losses for stage 1 (docs/SPEC.md, Training stages).

L1 to a stochastic teacher pulls the student to the conditional mean (flat prosody). These small
discriminators judge contours given the text, so the student, fed a per-utterance noise vector, can
produce sharp, varied prosody. Training only: the discriminators never ship.
"""
import torch
import torch.nn as nn
import torch.nn.functional as F

LF0_MEAN, LF0_STD = 5.3, 0.35      # rough log-Hz normalisation for the discriminator input


class _D(nn.Module):
    def __init__(self, in_ch, cond_ch, ch=96, layers=4):
        super().__init__()
        self.cond = nn.Conv1d(cond_ch, ch // 2, 1)
        self.inp = nn.Conv1d(in_ch + ch // 2, ch, 5, padding=2)
        self.convs = nn.ModuleList(nn.Conv1d(ch, ch, 5, padding=4 * 2 ** i // 2, dilation=2 ** i) for i in range(layers))
        self.out = nn.Conv1d(ch, 1, 3, padding=1)

    def forward(self, x, cond, mask):
        h = F.leaky_relu(self.inp(torch.cat([x, self.cond(cond)], 1)), 0.2) * mask
        feats = []
        for c in self.convs:
            h = F.leaky_relu(c(h), 0.2) * mask
            feats.append(h)
        return self.out(h) * mask, feats


class MultiScaleD(nn.Module):
    """Same discriminator at several time scales (avg-pooled input, condition and mask)."""

    def __init__(self, in_ch, cond_ch, scales=(1, 2, 4)):
        super().__init__()
        self.scales = scales
        self.ds = nn.ModuleList(_D(in_ch, cond_ch) for _ in scales)

    def forward(self, x, cond, mask):              # mask [N, 1, T]
        outs = []
        for s, d in zip(self.scales, self.ds):
            if s > 1:
                x, cond, mask = (F.avg_pool1d(t, s, s, ceil_mode=True) for t in (x, cond, mask))
                mask = (mask > 0.5).float()
            outs.append((*d(x, cond, mask), mask))
        return outs


def d_loss(real_outs, fake_outs):
    loss = 0
    for (r, _, m), (f, _, _) in zip(real_outs, fake_outs):
        n = m.sum().clamp(min=1)
        loss = loss + (((r - 1) ** 2) * m).sum() / n + ((f ** 2) * m).sum() / n
    return loss


def g_loss(real_outs, fake_outs):
    """LSGAN generator loss + feature matching (real features detached)."""
    adv, fm = 0, 0
    for (_, rf, m), (f, ff, _) in zip(real_outs, fake_outs):
        n = m.sum().clamp(min=1)
        adv = adv + (((f - 1) ** 2) * m).sum() / n
        for a, b in zip(rf, ff):
            fm = fm + ((a.detach() - b).abs() * m).sum() / (n * a.shape[1])
    return adv, fm


def contour_input(lf0, en, voiced, fmask):
    """[N, T] each -> [N, 2, T]: normalised log-F0 on (teacher-)voiced frames, energy."""
    lf = (lf0 - LF0_MEAN) / LF0_STD * voiced
    return torch.stack([lf, en], 1) * fmask[:, None]
