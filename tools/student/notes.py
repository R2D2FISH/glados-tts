"""GLaDOS's pitch as notes: held plateaus joined by fast glides (docs/HANDOFF-student.md, session 4).

Measured on the teacher's F0 (60 eval lines, 10.67 ms frames): ~2/3 of voiced time on plateaus held within
+-20 cents, median 85 ms; moves between them rise 10-90% in ~50 ms. The plateau levels are not on a semitone grid.
F0Net (L1-trained) undershoots: only ~half its note moves reach 90% of the teacher's interval.

- note_smooth: the adaptive replacement for smooth_f0's fixed Hann on log-F0. A bilateral filter whose range
  width follows the local jitter, so frame jitter and int8 steps (~16 cents) inside a note average out while note
  changes stay sharp (teacher: jitter 3.4 -> 2.5 cents, rise 64 -> 43 ms vs the Hann).
- TapHead + apply_taps: the learned version for the student: F0Net predicts a softmax kernel per frame
  (initialised to a Hann), applied to its own interpolated log-F0 on the CPU.
- plateaus / NoteTargets: the teacher's plateaus, for a note-level loss (plateau means and the intervals
  between consecutive plateaus).
- fuzzy_kf: the user's suggestion (2026-10-22): a fuzzy adaptive Kalman smoother with a hold/glide membership;
  removes in-note jitter and int8 steps almost entirely while leaving glides as they are.
- spread_loss: matches the size of pitch moves (RMS change over 2-8 frames) per utterance. The teacher's own
  notes are only loosely determined by the text (same line at 0.9x/1.1x speed: token-to-token moves differ by
  ~47 cents), so the L1 average shrinks moves to 0.70 of the teacher's; this keeps them full size.
"""
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from numpy.lib.stride_tricks import sliding_window_view
from scipy.ndimage import median_filter

C2 = 1200 / np.log(2)          # log-Hz -> cents


def note_smooth(lf, taps=9, s0=12.0, k=2.5, win=15, iters=2):
    """[T] log-F0 (unvoiced already interpolated) -> [T]. Range kernel width per frame:
    max(s0, k * rolling median |second difference|) in cents."""
    c = np.asarray(lf, np.float64) * C2
    h = taps // 2
    wt = np.hanning(taps + 2)[1:-1]
    for _ in range(iters):
        jit = median_filter(np.abs(np.diff(c, 2, prepend=c[0], append=c[-1])), size=win, mode='nearest')
        s = np.maximum(s0, k * jit)
        W = sliding_window_view(np.pad(c, h, mode='edge'), taps)
        wr = np.exp(-0.5 * ((W - c[:, None]) / s[:, None]) ** 2) * wt
        c = (wr * W).sum(1) / wr.sum(1)
    return (c / C2).astype(np.float32)


def plateaus(c, tol=20.0, minlen=5):
    """Greedy plateaus on a cents contour: maximal runs of >= minlen frames spanning <= 2*tol.
    -> [(start, end, median)]"""
    out, i, n = [], 0, len(c)
    while i < n:
        j = i + 1
        lo = hi = c[i]
        while j < n:
            lo, hi = min(lo, c[j]), max(hi, c[j])
            if hi - lo > 2 * tol:
                break
            j += 1
        if j - i >= minlen:
            out.append((i, j, float(np.median(c[i:j]))))
            i = j
        else:
            i += 1
    return out


def interp_np(lf, voiced):
    v = voiced > 0
    t = np.arange(len(v))
    return np.interp(t, t[v], lf[v]) if v.any() else np.full(len(v), 5.0)


class NoteTargets:
    """Per utterance (cached): the teacher's log-F0 interpolated and note_smoothed, and its plateaus
    (inside voiced runs, voicing edges trimmed by one frame)."""

    def __init__(self):
        self.cache = {}

    def __call__(self, it):
        if it.utt not in self.cache:
            sm = note_smooth(interp_np(it.log_f0, it.voiced))
            c = sm * C2
            v = it.voiced > 0
            segs = []
            idx = np.flatnonzero(np.diff(np.r_[0, v.astype(int), 0]))
            for a, b in zip(idx[::2], idx[1::2]):
                if b - a >= 8:
                    segs += [(a + 1 + p, a + 1 + q, m / C2) for p, q, m in plateaus(c[a + 1:b - 1])]
            self.cache[it.utt] = (sm, segs)
        return self.cache[it.utt]

    def batch(self, items, T, device):
        """-> target [N, T] (smoothed teacher log-F0), seg_id [N, T] (-1 off plateaus; global ids),
        seg_level [S], pairs [P, 2] (consecutive plateaus in one utterance)"""
        tgt = torch.zeros(len(items), T)
        sid = torch.full((len(items), T), -1, dtype=torch.long)
        levels, pairs = [], []
        for i, it in enumerate(items):
            sm, segs = self(it)
            tgt[i, :len(sm)] = torch.from_numpy(sm)
            first = len(levels)
            for k, (a, b, m) in enumerate(segs):
                sid[i, a:b] = len(levels)
                levels.append(m)
                if k:
                    pairs.append((len(levels) - 2, len(levels) - 1))
        return (tgt.to(device), sid.to(device), torch.tensor(levels, dtype=torch.float32, device=device),
                torch.tensor(pairs, dtype=torch.long, device=device).view(-1, 2))


def note_loss(lf, sid, levels, pairs):
    """L1 of the student's mean log-F0 over each teacher plateau vs its level, and of the intervals between
    consecutive plateaus (the note-to-note moves the L1-trained F0Net undershoots)."""
    if len(levels) == 0:
        z = lf.sum() * 0
        return z, z
    m = sid >= 0
    S = len(levels)
    tot = torch.zeros(S, device=lf.device).index_add(0, sid[m], lf[m])
    cnt = torch.zeros(S, device=lf.device).index_add(0, sid[m], torch.ones_like(lf[m]))
    mean = tot / cnt.clamp(min=1)
    lvl = (mean - levels).abs().mean()
    if len(pairs) == 0:
        return lvl, lvl * 0
    iv = ((mean[pairs[:, 1]] - mean[pairs[:, 0]]) - (levels[pairs[:, 1]] - levels[pairs[:, 0]])).abs().mean()
    return lvl, iv


class TapHead(nn.Module):
    """F0Net hidden [N, ch, T] -> per-frame kernel logits [N, K, T], initialised to a Hann window
    (zero weights, bias = log Hann). On the device: K more output channels of F0Net's last layer."""

    def __init__(self, ch=128, k=9):
        super().__init__()
        self.k = k
        self.proj = nn.Conv1d(ch, k, 1)
        nn.init.zeros_(self.proj.weight)
        with torch.no_grad():
            self.proj.bias.copy_(torch.log(torch.hann_window(k + 2, periodic=False)[1:-1]))

    def forward(self, h):
        return self.proj(h)


def apply_taps(lf, logits):
    """lf [N, T] (interpolated log-F0), logits [N, K, T] -> [N, T]: sum_j softmax_j * lf[t + j - K//2]
    (edges replicated)."""
    k = logits.shape[1]
    win = F.pad(lf[:, None], (k // 2, k // 2), mode='replicate').unfold(-1, k, 1)[:, 0]   # [N, T, K]
    return (win * torch.softmax(logits, 1).transpose(1, 2)).sum(-1)


SPREAD_LAGS = (2, 4, 8)


def spread_loss(lf, tgt, vm, lags=SPREAD_LAGS):
    """Derivative-size control: per utterance and lag k, |log| of the ratio of the student's to the teacher's
    RMS log-F0 change over k frames (frames voiced at both ends). Says nothing about where moves go (the L1 and
    note losses do); stops the L1 average shrinking them (move size 0.70 of the teacher's) without letting an
    adversary inflate them (swap D 1.2-1.4)."""
    loss = 0
    for k in lags:
        m = vm[:, k:] * vm[:, :-k]
        n = m.sum(1)
        ok = n > 4
        ds = ((lf[:, k:] - lf[:, :-k]) ** 2 * m).sum(1) / n.clamp(min=1)
        dt = ((tgt[:, k:] - tgt[:, :-k]) ** 2 * m).sum(1) / n.clamp(min=1)
        r = 0.5 * (torch.log(ds + 1e-8) - torch.log(dt + 1e-8))
        loss = loss + (r.abs() * ok).sum() / ok.sum().clamp(min=1)
    return loss / len(lags)


def fuzzy_kf(lf, q_hold=30.0, q_glide=1000.0, a=6.0, b=0.0, r0=6.0, k=1.5, ema=0.0, win=15, return_mu=False):
    """Fuzzy adaptive Kalman smoother on [T] log-F0 (unvoiced interpolated) -> [T]. State [pitch, velocity] in
    cents, constant-velocity model, white-noise acceleration q. Per frame, degree of mismatch DoM = (EMA of)
    innovation^2 / the innovation variance expected while holding; fuzzy 'glide' membership
    mu = sigmoid(a * (log DoM - b)); q = q_hold * (q_glide / q_hold) ** mu. Measurement noise from the local jitter
    (r0 floor). Forward filter then Rauch-Tung-Striebel backward pass, so no lag. Teacher (60 eval lines): in-note
    jitter 6.4 -> 0.4 cents with glide rise (53 ms) and note completion (99%) unchanged; F0Net with int8 steps
    -> 0.1 cents. q_hold sets how much in-note movement survives: 0.3 -> 0.4 cents sounded over-autotuned
    (listening, 2026-10-22); 30 -> 2.4 cents (default); 100 -> 3.5 cents (the Hann's level). Glides are the same
    at every setting. A few dozen float ops per frame on the CPU."""
    z = np.asarray(lf, float) * C2; T = len(z)
    jit = median_filter(np.abs(np.diff(z, 2, prepend=z[0], append=z[-1])), size=win, mode='nearest')
    R = np.maximum(r0, k * jit) ** 2
    F = np.array([[1., 1.], [0., 1.]]); G = np.array([[1/3, 1/2], [1/2, 1.]])
    x = np.array([z[0], 0.]); P = np.diag([R[0], 100.])
    xs = np.zeros((T, 2)); Ps = np.zeros((T, 2, 2)); xp_ = np.zeros((T, 2)); Pp_ = np.zeros((T, 2, 2)); mus = np.zeros(T)
    m2 = R[0]
    for t in range(T):
        if t:
            xp = F @ x
            S0 = (F @ P @ F.T)[0, 0] + q_hold / 3 + R[t]            # expected innovation variance if holding
            e = z[t] - xp[0]
            m2 = ema * m2 + (1 - ema) * e * e
            mu = 1 / (1 + np.exp(-a * (np.log(m2 / S0 + 1e-9) - b)))
            q = q_hold * (q_glide / q_hold) ** mu
            Pp = F @ P @ F.T + q * G
        else:
            xp, Pp, mu = x, P, 0.
        mus[t] = mu; xp_[t] = xp; Pp_[t] = Pp
        S = Pp[0, 0] + R[t]; K = Pp[:, 0] / S
        x = xp + K * (z[t] - xp[0]); P = Pp - np.outer(K, Pp[0])
        xs[t] = x; Ps[t] = P
    for t in range(T - 2, -1, -1):                                  # RTS
        C = Ps[t] @ F.T @ np.linalg.inv(Pp_[t + 1])
        xs[t] = xs[t] + C @ (xs[t + 1] - xp_[t + 1]); Ps[t] = Ps[t] + C @ (Ps[t + 1] - Pp_[t + 1]) @ C.T
    out = (xs[:, 0] / C2).astype(np.float32)
    return (out, mus) if return_mu else out
