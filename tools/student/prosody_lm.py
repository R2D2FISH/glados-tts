"""Tiny RWKV over words: picks each word's pitch contour code (prosody_codes.py), conditioned on its own previous
picks, so the student commits to one deliberate pattern instead of averaging the teacher's alternatives.

One step per segment (word or separator). Input per step: the frozen stage-1 PhonemeNet features averaged over the
segment's tokens (the bidirectional LSTM in there supplies whole-sentence look-ahead), the preset's frame style,
log segment length and a word flag, plus the previous step's code. RWKV-4 style blocks (token shift; time-mix with
a per-channel exponentially decaying WKV recurrence, numerically stable form; squared-ReLU channel-mix). Fixed-size
state, a few small matrix-vector products per word: runs on the K210's CPU. Loss: cross-entropy on word segments,
previous codes teacher-forced; decoding is greedy (or low temperature).

    python -m tools.student.prosody_lm --out work/student/prosody_lm \
        --codes work/student/codes_k64.pkl
"""
import argparse
import json
import pickle
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from tools.student.data import load_split
from tools.student.k210_f0net import load as load_stage1
from tools.student.prosody_codes import FIRST, segments
from tools.student import packed
from tools.paths import DATA


def wkv_parallel(k, v, w, u, max_elems=48_000_000):
    """The RWKV-4 time-mix sums without the Python time loop (which made training CPU-bound: ~10 tiny kernels per
    step per word). out_t = sum_i a_ti v_i / sum_i a_ti with log a_ti = (t-1-i) w + k_i for i < t, u + k_t at i = t,
    none for i > t: a per-channel softmax over i. [N, T, d] each; T is a sentence's segments (tens), so the
    [N, T, T, d] logits are small; the batch is split if they would not be."""
    N, T, d = k.shape
    i = torch.arange(T, device=k.device)
    lag = (i[:, None] - 1 - i[None, :]).to(k.dtype)                       # [t, i]
    causal = i[None, :] < i[:, None]; diag = i[None, :] == i[:, None]
    step = max(1, max_elems // max(T * T * d, 1))
    outs = []
    for s in range(0, N, step):
        kk, vv = k[s:s + step], v[s:s + step]
        lo = lag[None, :, :, None] * w + kk[:, None, :, :]                 # [n, t, i, d]
        lo = torch.where(diag[None, :, :, None], (u + kk)[:, None, :, :].expand_as(lo), lo)
        lo = lo.masked_fill(~(causal | diag)[None, :, :, None], float('-inf'))
        outs.append((torch.softmax(lo, 2) * vv[:, None, :, :]).sum(2))
    return torch.cat(outs)


class TimeMix(nn.Module):
    def __init__(self, d):
        super().__init__()
        self.mix_k, self.mix_v, self.mix_r = (nn.Parameter(torch.full((d,), 0.5)) for _ in range(3))
        self.decay = nn.Parameter(torch.linspace(-3, 1, d))      # w = -exp(decay): per-channel memory length
        self.first = nn.Parameter(torch.zeros(d))                # u: bonus for the current step
        self.k, self.v, self.r, self.o = (nn.Linear(d, d, bias=False) for _ in range(4))
        self.loop = False      # True: the step-by-step recurrence (reference); False: the same sums in parallel

    def forward(self, x):                                        # [N, T, d]
        xx = F.pad(x, (0, 0, 1, -1))                             # token shift: previous step
        k = self.k(x * self.mix_k + xx * (1 - self.mix_k))
        v = self.v(x * self.mix_v + xx * (1 - self.mix_v))
        r = torch.sigmoid(self.r(x * self.mix_r + xx * (1 - self.mix_r)))
        w, u = -torch.exp(self.decay), self.first
        if not self.loop:
            return self.o(r * wkv_parallel(k, v, w, u))
        N, T, d = x.shape
        aa = x.new_zeros(N, d); bb = x.new_zeros(N, d); pp = x.new_full((N, d), -1e30)
        out = []
        for t in range(T):
            kt, vt = k[:, t], v[:, t]
            ww = u + kt
            p = torch.maximum(pp, ww)
            e1, e2 = torch.exp(pp - p), torch.exp(ww - p)
            out.append((e1 * aa + e2 * vt) / (e1 * bb + e2))
            ww = pp + w
            p = torch.maximum(ww, kt)
            e1, e2 = torch.exp(ww - p), torch.exp(kt - p)
            aa, bb, pp = e1 * aa + e2 * vt, e1 * bb + e2, p
        return self.o(r * torch.stack(out, 1))


class ChannelMix(nn.Module):
    def __init__(self, d, hidden):
        super().__init__()
        self.mix_k, self.mix_r = nn.Parameter(torch.full((d,), 0.5)), nn.Parameter(torch.full((d,), 0.5))
        self.k, self.v, self.r = nn.Linear(d, hidden, bias=False), nn.Linear(hidden, d, bias=False), nn.Linear(d, d, bias=False)

    def forward(self, x):
        xx = F.pad(x, (0, 0, 1, -1))
        k = torch.relu(self.k(x * self.mix_k + xx * (1 - self.mix_k))) ** 2
        return torch.sigmoid(self.r(x * self.mix_r + xx * (1 - self.mix_r))) * self.v(k)


class Block(nn.Module):
    def __init__(self, d, hidden):
        super().__init__()
        self.ln1, self.ln2 = nn.LayerNorm(d), nn.LayerNorm(d)
        self.att, self.ffn = TimeMix(d), ChannelMix(d, hidden)

    def forward(self, x):
        x = x + self.att(self.ln1(x))
        return x + self.ffn(self.ln2(x))


def rev(x, lens):
    """reverse each sample's first lens[i] steps, padding stays at the end: [N, T, d]"""
    N, T, _ = x.shape
    t = torch.arange(T, device=x.device)[None].expand(N, T)
    ln = torch.as_tensor(lens, device=x.device)[:, None]
    idx = torch.where(t < ln, ln - 1 - t, t)
    return x.gather(1, idx[..., None].expand_as(x))


class BiBlock(Block):
    """RWKV block with a second, backward time-mix (hybrid_bi): the forward recurrence tells each word how far it is
    from the sentence start, the backward one how far from the end (where the phrase-final figures live); attention
    in this model has no positional encoding, so order comes only from these."""

    def __init__(self, d, hidden):
        super().__init__(d, hidden)
        self.att_b = TimeMix(d)

    def forward(self, x, lens):
        h = self.ln1(x)
        x = x + self.att(h) + rev(self.att_b(rev(h, lens)), lens)
        return x + self.ffn(self.ln2(x))


class AttnBlock(nn.Module):
    """Bidirectional self-attention over the sentence's segments (HART, arXiv 2610.12883: interleaving attention with
    RWKV lets every position query the history directly instead of through the recurrent state's decay)."""

    def __init__(self, d, hidden, heads=4):
        super().__init__()
        self.ln1, self.ln2 = nn.LayerNorm(d), nn.LayerNorm(d)
        self.att = nn.MultiheadAttention(d, heads, batch_first=True)
        self.ffn = nn.Sequential(nn.Linear(d, hidden), nn.GELU(), nn.Linear(hidden, d))

    def forward(self, x, pad=None):
        h = self.ln1(x)
        x = x + self.att(h, h, h, key_padding_mask=pad, need_weights=False)[0]
        return x + self.ffn(self.ln2(x))


class RelAttnBlock(AttnBlock):
    """attn_rel, the conventional control: self-attention with a learned per-head bias on the clipped relative
    distance (T5-style, +-REL words) supplying order, no recurrence"""
    REL = 16

    def __init__(self, d, hidden, heads=4):
        super().__init__(d, hidden, heads)
        self.heads = heads
        self.bias = nn.Parameter(torch.zeros(heads, 2 * self.REL + 1))

    def forward(self, x, pad=None):
        N, T, _ = x.shape
        r = torch.arange(T, device=x.device)
        rel = (r[None] - r[:, None]).clamp(-self.REL, self.REL) + self.REL
        mask = self.bias[:, rel]                                            # [heads, T, T]
        if pad is not None:
            mask = mask[None] + torch.where(pad, float('-inf'), 0.0)[:, None, None, :]
            mask = mask.reshape(N * self.heads, T, T)
        else:
            mask = mask[None].expand(N, -1, -1, -1).reshape(N * self.heads, T, T)
        h = self.ln1(x)
        x = x + self.att(h, h, h, attn_mask=mask, need_weights=False)[0]
        return x + self.ffn(self.ln2(x))


class ProsodyLM(nn.Module):
    def __init__(self, in_dim, n_codes, d=128, layers=2, hidden=256, code_dim=32, ar=True, dropout=0.1, prefill=True,
                 arch='rwkv', delivery_dim=0, n_peak=0, deliv_dropout=0.0, n_dcodes=0, dcode_hier=None, n_scodes=0):
        super().__init__()
        # per-segment state codes (phrase_states.py oracle): one of K states per segment, set as cur_scode [N, T]
        # before each call
        self.scode_emb = nn.Embedding(n_scodes, d) if n_scodes else None
        self.cur_scode = None
        # delivery codes (delivery_codes.py): the line's committed reading, one of K modes, added to every segment
        # (index K = none); dcode_head predicts the mode from a pass that doesn't see it
        self.n_dcodes = n_dcodes
        self.dcode_emb = nn.Embedding(n_dcodes + 1, d) if n_dcodes else None
        # hierarchical codes (C coarse x F fine): the head predicts the coarse mode; dcode_fine the sub-mode given the
        # coarse one (its embedding added to the pooled state). Leaf = coarse * F + fine.
        self.dcode_hier = tuple(dcode_hier) if dcode_hier else None
        if self.dcode_hier:
            C, Fn = self.dcode_hier
            self.dcode_head = nn.Linear(d, C)
            self.dcode_cemb = nn.Embedding(C, d)
            self.dcode_fine = nn.Linear(d, Fn)
        else:
            self.dcode_head = nn.Linear(d, n_dcodes) if n_dcodes else None
        self.last_dcode_logits, self.last_pooled = None, None

        # the sentence's delivery read from the state after prefill (the user's idea): supervised with the teacher's
        # per-line style, then handed to F0Net's FiLM with the word codes
        self.deliv = nn.Linear(d, delivery_dim) if delivery_dim else None
        self.deliv_drop = nn.Dropout(deliv_dropout)     # the style target is unique per line: easy to memorize
        self.arch = arch
        if arch in ('hybrid', 'hybrid_bi', 'attn_rel'):    # non-autoregressive, whole sentence at once
            ar, prefill = False, False
        self.n_codes, self.ar, self.prefill = n_codes, ar, prefill
        self.code = nn.Embedding(n_codes + 2, code_dim)           # + BOS, + PROMPT (prefill steps)
        self.inp = nn.Linear(in_dim + code_dim, d)
        self.ln0 = nn.LayerNorm(d)
        # hybrid: RWKV and attention 1:1; hybrid_bi: the RWKV blocks also run backward; attn_rel: attention only,
        # with relative position bias (the conventional tiny transformer)
        mk = {'hybrid': lambda i: AttnBlock(d, hidden) if i % 2 else Block(d, hidden),
              'hybrid_bi': lambda i: AttnBlock(d, hidden) if i % 2 else BiBlock(d, hidden),
              'attn_rel': lambda i: RelAttnBlock(d, hidden)}.get(arch, lambda i: Block(d, hidden))
        self.blocks = nn.ModuleList(mk(i) for i in range(layers))
        self.ln_out = nn.LayerNorm(d)
        self.head = nn.Linear(d, n_codes)
        # settle_peak codebooks (prosody_codes): the word's upper-note bin from the same state, beside its settle level
        self.peak = nn.Linear(d, n_peak) if n_peak else None
        self.drop = nn.Dropout(dropout)

    def fine_logits(self, coarse):
        """[N] coarse modes -> [N, F] sub-mode logits, from the last forward pass's pooled state"""
        return self.dcode_fine(self.ln_out(self.last_pooled) + self.dcode_cemb(coarse))

    def forward(self, feats, prev, lens=None, return_delivery=False, return_peak=False, dcode=None):   # [N, T, in_dim], [N, T] previous codes (BOS first)
        """With prefill (default), the state first reads every segment of the sentence (PROMPT in the code slot),
        then decodes from word 1: the plan for the whole sentence (how it ends: question, exclamation, a list
        resolving) is in the state before the first pick. The freshest part of the state is the sentence end."""
        f = self.drop(feats)
        c = self.code(prev) if self.ar else self.code(torch.full_like(prev, self.n_codes))
        x = self.inp(torch.cat([f, c], -1))
        if self.dcode_emb is not None:
            dc = dcode if dcode is not None else torch.full((x.shape[0],), self.n_dcodes, dtype=torch.long, device=x.device)
            x = x + self.dcode_emb(dc)[:, None, :]
        if self.scode_emb is not None and self.cur_scode is not None:
            x = x + self.scode_emb(self.cur_scode[:, :x.shape[1]])
        if self.prefill:
            N, T, _ = x.shape
            lens = lens if lens is not None else [T] * N
            xp = self.inp(torch.cat([f, self.code(torch.full_like(prev, self.n_codes + 1))], -1))
            full = x.new_zeros(N, 2 * T, x.shape[-1])
            for i, n in enumerate(lens):                         # [prefill_1..n, decode_1..T] per sample
                full[i, :n] = xp[i, :n]
                full[i, n:n + T] = x[i]
            x = full
        x = self.ln0(x)
        pad = None
        if self.arch in ('hybrid', 'hybrid_bi', 'attn_rel'):
            N, T = x.shape[:2]
            ln = torch.tensor(lens if lens is not None else [T] * N, device=x.device)
            pad = torch.arange(T, device=x.device)[None] >= ln[:, None]
        for b in self.blocks:
            if isinstance(b, AttnBlock):
                x = b(x, pad)
            elif isinstance(b, BiBlock):
                x = b(x, lens if lens is not None else [x.shape[1]] * x.shape[0])
            else:
                x = b(x)
        if self.dcode_head is not None:      # (no prefill with delivery codes: the hybrid family)
            L_ = lens if lens is not None else [x.shape[1]] * x.shape[0]
            pooled = torch.stack([x[i, :n].mean(0) for i, n in enumerate(L_)])
            self.last_pooled = pooled
            self.last_dcode_logits = self.dcode_head(self.ln_out(pooled))
        deliv = None
        if self.deliv is not None:
            N_ = x.shape[0]
            L_ = lens if lens is not None else [x.shape[1]] * N_
            if self.prefill:      # the state at the end of the prefill: it has read the whole sentence
                pooled = torch.stack([x[i, n - 1] for i, n in enumerate(L_)])
            else:                 # no prefill (hybrid): the mean over the sentence's segments
                pooled = torch.stack([x[i, :n].mean(0) for i, n in enumerate(L_)])
            deliv = self.deliv(self.deliv_drop(self.ln_out(pooled)))
        if self.prefill:
            x = torch.stack([x[i, n:n + T] for i, n in enumerate(lens)])
        h = self.ln_out(x)
        lo = self.head(h)
        if return_peak:
            return lo, deliv, (self.peak(h) if self.peak is not None else None)
        return (lo, deliv) if return_delivery else lo

    @torch.no_grad()
    def pick_dcode(self, feats, lens=None, temperature=0.0, gen=None, fine_temp=0.0):
        """delivery code from text alone (a pass with no code): the top mode, or sampled at `temperature`"""
        N, T, _ = feats.shape
        self(feats, torch.full((N, T), self.n_codes, dtype=torch.long, device=feats.device), lens)
        lo = self.last_dcode_logits
        pick = lambda l, t: l.argmax(-1) if t <= 0 else torch.multinomial(torch.softmax(l / t, -1), 1, generator=gen)[:, 0]
        if not self.dcode_hier:
            return pick(lo, temperature)
        c = pick(lo, temperature)
        return c * self.dcode_hier[1] + pick(self.fine_logits(c), fine_temp)

    @torch.no_grad()
    def decode(self, feats, temperature=0.0, gen=None, lens=None, dcode=None):
        """Greedy (or sampled) left to right; recomputes the causal pass each step (T ~ 30 words): fine offline.
        Output t depends only on the prefill and decode steps <= t, so later placeholder codes don't leak."""
        N, T, _ = feats.shape
        if not self.ar:                # no feedback: one pass
            lo = self(feats, torch.full((N, T), self.n_codes, dtype=torch.long, device=feats.device), lens, dcode=dcode)
            return lo.argmax(-1) if temperature <= 0 else torch.multinomial(
                torch.softmax(lo.reshape(N * T, -1) / temperature, -1), 1, generator=gen).view(N, T)
        prev = torch.full((N, T), self.n_codes, dtype=torch.long, device=feats.device)
        out = torch.zeros(N, T, dtype=torch.long, device=feats.device)
        for t in range(T):
            lo = self(feats, prev, lens, dcode=dcode)[:, t]
            c = lo.argmax(-1) if temperature <= 0 else torch.multinomial(torch.softmax(lo / temperature, -1), 1, generator=gen)[:, 0]
            out[:, t] = c
            if t + 1 < T:
                prev[:, t + 1] = c
        return out


@torch.no_grad()
def segment_features(items, phon, sproj, device, batch=64, clip_style=None, ext=None):
    """utt -> (feats [S, 192 + 16 + 2] float32, segs). PhonemeNet features averaged per segment, the preset's
    frame style, log segment length (frames), word flag. ext = (dir, key): the teacher's per-segment latents
    (teacher_latents.py) in place of PhonemeNet's features, an upper-bound diagnostic (not runtime-available)."""
    out = {}
    order = sorted(range(len(items)), key=lambda i: len(items[i].tokens))
    for s in range(0, len(order), batch):
        its = [items[i] for i in order[s:s + batch]]
        L = max(len(it.tokens) for it in its)
        tok = torch.zeros(len(its), L, dtype=torch.long)
        for i, it in enumerate(its):
            tok[i, :len(it.tokens)] = torch.from_numpy(it.tokens)
        st = torch.from_numpy(np.stack([it.style for it in its])).to(device)
        s_phon, s_frame = sproj(st)
        feats, _ = phon(tok.to(device), torch.tensor([len(it.tokens) for it in its]), s_phon, sproj.films(st).get('dur'))
        feats, s_frame = feats.cpu().numpy(), s_frame.cpu().numpy()
        for i, it in enumerate(its):
            segs = segments(it.tokens)
            e = np.r_[0, np.cumsum(it.frames)]
            extra = clip_style[it.utt] if clip_style is not None else np.zeros(0, np.float32)
            if ext is not None:
                z = packed.load(Path(ext[0]).expanduser() / f'{it.utt}.npz')
                if ext[1] == 'bert_s':     # PL-BERT context + the line's prosodic style (dur's last 128 channels are s itself)
                    tf = np.concatenate([z['bert'], z['dur'][:, 512:]], 1).astype(np.float32)
                else:
                    tf = z[ext[1]].astype(np.float32)
                rows = [np.r_[tf[k], s_frame[i], np.log(max(e[b] - e[a], 1)) / 3, float(word), extra]
                        for k, (a, b, word) in enumerate(segs)]
            else:
                rows = [np.r_[feats[i, :, a:b].mean(1), s_frame[i], np.log(max(e[b] - e[a], 1)) / 3, float(word), extra]
                        for a, b, word in segs]
            out[it.utt] = (np.stack(rows).astype(np.float32), segs)
    return out


class WordCRF(nn.Module):
    """Linear-chain CRF over the words of a sentence (separators skipped): emissions from the (non-autoregressive)
    model's logits, a learned code-to-code transition table, exact joint decoding by Viterbi. The coordination the
    autoregressive model was meant to give, without feeding back its own picks (which drifted)."""

    def __init__(self, n, emit_scale=False):
        super().__init__()
        self.trans = nn.Parameter(torch.zeros(n, n))
        self.start, self.end = nn.Parameter(torch.zeros(n)), nn.Parameter(torch.zeros(n))
        # on top of a frozen per-word model (crf_sample.py): its log-probs are the emissions, times a learned scale
        self.scale = nn.Parameter(torch.ones(())) if emit_scale else None

    def emit(self, E):
        return E * self.scale if self.scale is not None else E

    @torch.no_grad()
    def sample(self, E, m, gen=None):
        """Exact joint draws (forward filtering, backward sampling): [N, L, K] emissions, [N, L] mask -> [N, L].
        Viterbi gives the single most likely line, which narrows the melody the way greedy picks do."""
        N, L, K = E.shape
        a = self.start[None] + E[:, 0]; alphas = [a]
        for t in range(1, L):
            nxt = torch.logsumexp(a[:, :, None] + self.trans[None] + E[:, t, None, :], 1)
            a = torch.where(m[:, t][:, None], nxt, a); alphas.append(a)
        last = (m.sum(1) - 1).clamp(min=0)
        out = torch.zeros(N, L, dtype=torch.long, device=E.device)
        draw = lambda lp: torch.multinomial(torch.softmax(lp, -1), 1, generator=gen)[:, 0]
        cur = draw(torch.stack([alphas[int(l)][i] for i, l in enumerate(last)]) + self.end[None])
        for i, l in enumerate(last): out[i, l] = cur[i]
        for t in range(L - 2, -1, -1):
            act = t < last                                       # rows still inside their sentence at t + 1
            nxt_c = out[:, t + 1]
            c = draw(alphas[t] + self.trans[:, nxt_c].T)
            out[:, t] = torch.where(act, c, out[:, t])
        return out

    @staticmethod
    def words(lo, y):
        """[N, T, K] logits, [N, T] targets (-100 off words) -> packed [N, L, K], [N, L], mask [N, L], index lists"""
        idx = [torch.nonzero(y[i] >= 0).flatten() for i in range(len(y))]
        L = max(1, max(len(ix) for ix in idx))
        E = lo.new_zeros(len(y), L, lo.shape[-1]); tg = y.new_zeros(len(y), L); m = torch.zeros(len(y), L, dtype=torch.bool, device=lo.device)
        for i, ix in enumerate(idx):
            E[i, :len(ix)] = lo[i, ix]; tg[i, :len(ix)] = y[i, ix]; m[i, :len(ix)] = True
        return E, tg, m, idx

    def nll(self, E, tg, m):
        N, L, K = E.shape
        score = self.start[tg[:, 0]] + E[:, 0].gather(1, tg[:, :1])[:, 0]
        alpha = self.start[None] + E[:, 0]
        for t in range(1, L):
            mt = m[:, t]
            score = score + torch.where(mt, self.trans[tg[:, t - 1], tg[:, t]] + E[:, t].gather(1, tg[:, t:t + 1])[:, 0], torch.zeros_like(score))
            nxt = torch.logsumexp(alpha[:, :, None] + self.trans[None] + E[:, t, None, :], 1)
            alpha = torch.where(mt[:, None], nxt, alpha)
        last = tg.gather(1, (m.sum(1) - 1).clamp(min=0)[:, None])[:, 0]
        score = score + self.end[last]
        logz = torch.logsumexp(alpha + self.end[None], 1)
        n = m.any(1)
        return ((logz - score) * n).sum() / m.sum().clamp(min=1)

    @torch.no_grad()
    def viterbi(self, E, m):
        N, L, K = E.shape
        v = self.start[None] + E[:, 0]
        back = []
        for t in range(1, L):
            s_ = v[:, :, None] + self.trans[None]
            best, arg = s_.max(1)
            nv = best + E[:, t]
            mt = m[:, t][:, None]
            back.append(torch.where(mt, arg, torch.arange(K, device=E.device)[None].expand(N, K)))
            v = torch.where(mt, nv, v)
        out = torch.zeros(N, L, dtype=torch.long, device=E.device)
        cur = (v + self.end[None]).argmax(1)
        out[:, L - 1] = cur
        for t in range(L - 2, -1, -1):
            cur = back[t].gather(1, cur[:, None])[:, 0]
            out[:, t] = cur
        return out


def make_batch(utts, F_, codes, device, peaks=None):
    T = max(len(F_[u][1]) for u in utts)
    D = next(iter(F_.values()))[0].shape[1]
    x = torch.zeros(len(utts), T, D); y = torch.full((len(utts), T), -100, dtype=torch.long)
    yp = torch.full((len(utts), T), -100, dtype=torch.long)
    for i, u in enumerate(utts):
        f, segs = F_[u]
        x[i, :len(f)] = torch.from_numpy(f)
        tc = codes[u]
        for k, (a, b, word) in enumerate(segs):
            if word:                       # separators are always BREAK (0): not scored; shifted() feeds them as 0
                y[i, k] = int(tc[a])
                if peaks is not None and peaks[u][a] >= 0:
                    yp[i, k] = int(peaks[u][a])
    if peaks is not None:
        return x.to(device), y.to(device), [len(F_[u][1]) for u in utts], yp.to(device)
    return x.to(device), y.to(device), [len(F_[u][1]) for u in utts]


def shifted(y, bos):
    prev = torch.roll(y.clamp(min=0), 1, 1)
    prev[:, 0] = bos
    return prev


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--codes', required=True)
    ap.add_argument('--stage1', default=str(DATA / 'student/stage1_presets_pos/best.pt'))
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--d', type=int, default=128)
    ap.add_argument('--layers', type=int, default=2)
    ap.add_argument('--hidden', type=int, default=256)
    ap.add_argument('--no-prefill', action='store_true', help='start decoding with an empty state')
    ap.add_argument('--clip-style', action='store_true', help="diagnostic: append the clip's own teacher style vector "
                    '(not available at runtime; the student uses the preset centre) to test for a within-preset delivery latent')
    ap.add_argument('--pred-style', action='store_true', help="append the line's PREDICTED delivery (train_swapd.utterance_styles "
                    "'pred': ridge from mean phoneme-encoder features; runtime-available) in the --clip-style slot")
    ap.add_argument('--arch', choices=['rwkv', 'hybrid', 'hybrid_bi', 'attn_rel'], default='rwkv', help='hybrid: RWKV + bidirectional attention 1:1, non-autoregressive')
    ap.add_argument('--no-ar', action='store_true', help='ignore previous codes (independent per-word classifier, for comparison)')
    ap.add_argument('--ss', type=float, default=0.0, help='scheduled sampling: final fraction of previous codes replaced by the '
                    "model's own (sampled) picks from a teacher-forced first pass; ramps up linearly over training")
    ap.add_argument('--delivery-dim', type=int, default=0, help='delivery head: predict the top-k PCs of the line\'s '
                    'within-preset teacher style deviation from the sentence state (auxiliary loss)')
    ap.add_argument('--delivery-w', type=float, default=1.0)
    ap.add_argument('--crf', action='store_true', help='WordCRF on top of a non-autoregressive model (use with --no-ar or --arch hybrid)')
    ap.add_argument('--epochs', type=int, default=30)
    ap.add_argument('--batch', type=int, default=64)
    ap.add_argument('--lr', type=float, default=1e-3)
    ap.add_argument('--distill-manifest', default='distill_books', help='manifest name for --distill')
    ap.add_argument('--distill', action='store_true', help='add the prosody-only distillation lines (render_distill) to '
                    'the training set (needs codes made with prosody_codes --distill); validation is unchanged')
    ap.add_argument('--ext-feats', help="diagnostic: teacher_latents.py dir; the teacher's per-segment latents replace "
                    "PhonemeNet's features (an upper bound for distilling them; not available at runtime)")
    ap.add_argument('--ext-key', default='bert', choices=['bert', 'dur', 'bert_s'])
    ap.add_argument('--prose-val', type=int, default=0, help='hold out this many distillation lines (fixed by utt id) '
                    'as a second validation set: how well the teacher\'s prose readings are learned, beside the corpus val')
    ap.add_argument('--style-fit', choices=['all', 'corpus'], default='all', help="delivery head: fit the preset means and "
                    "PCA of the style target on all training lines or on the corpus only (the prose is ~85%% of the lines "
                    "and would otherwise define the coordinates the corpus lines are scored in)")
    ap.add_argument('--distill-until', type=int, default=0, help='use the distillation lines for epochs 1..N only, then '
                    'the corpus alone (the prose as training wheels; 0 = every epoch)')
    ap.add_argument('--adaptive-mix', action='store_true', help='per-domain (corpus / prose) and per-term (melody / style) '
                    'loss weights steered by held-out regression: every --mix-every steps each domain is scored on its own '
                    'steering set (1000 lines held out of training, not the reported val), and w ~ exp(eta * (L - best L) / '
                    'best L), mean 1 per term: a domain that starts slipping gets weight until it recovers (group-DRO / '
                    'DoReMi-like; the user\'s "modulate the split to equalize the losses", 2026-10-24)')
    ap.add_argument('--mix-every', type=int, default=1000)
    ap.add_argument('--mix-global', action='store_true', help='--adaptive-mix second lever: when both domains regress on '
                    'a term together (shared overfitting, which redistributing between domains cannot fix), scale the whole '
                    'term by exp(-eta * mean regression), floor 0.1; it recovers as the regression does')
    ap.add_argument('--deliv-dropout', type=float, default=0.0, help='dropout before the delivery (style) head')
    ap.add_argument('--mix-eta', type=float, default=4.0)
    ap.add_argument('--deliv-codes', help='delivery_codes.py pkl: condition on the line\'s delivery mode (the true one in '
                    'training, the predicted one at runtime) and predict it from text')
    ap.add_argument('--dcode-null', type=float, default=0.3, help='share of batches run without the code: they train the '
                    'code head (it must not see the code) and the unconditional melody')
    ap.add_argument('--dcode-w', type=float, default=1.0)
    ap.add_argument('--no-batch-cache', action='store_true', help='rebuild every batch each step (the old behaviour; '
                    'the cache keeps all batches on the device, ~3 GB for the full distillation set)')
    ap.add_argument('--seg-codes', help='phrase_states.py pkl: a state per segment, given at train AND eval (oracle test)')
    ap.add_argument('--distill-frac', type=float, default=1.0, help='train on this share of the distillation lines (learning curve)')
    ap.add_argument('--device', default='cuda')
    args = ap.parse_args()
    out = Path(args.out).expanduser(); out.mkdir(parents=True, exist_ok=True)
    dev = torch.device(args.device)
    cb = pickle.load(open(Path(args.codes).expanduser(), 'rb'))
    codes, n_codes = cb['token_codes'], FIRST + cb['k']
    peaks, n_peak = (cb['token_shapes'], cb['n_shapes']) if cb.get('peak_mode') else (None, 0)
    dcb = pickle.load(open(Path(args.deliv_codes).expanduser(), 'rb')) if args.deliv_codes else None
    dct = (lambda us: torch.tensor([dcb['code'][u] for u in us], device=dev)) if dcb else None
    scb = pickle.load(open(Path(args.seg_codes).expanduser(), 'rb')) if args.seg_codes else None

    sc_cache, mb_cache = {}, {}

    def set_scode(m, us, T):
        if scb is None:
            return
        key = tuple(us)
        if key not in sc_cache:
            sc = torch.zeros(len(us), T, dtype=torch.long)
            for i, u in enumerate(us):
                s = scb['seg'].get(u)
                if s is not None:
                    sc[i, :len(s)] = torch.from_numpy(s.astype(np.int64))[:T]
            sc_cache[key] = sc.to(dev)
        m.cur_scode = sc_cache[key]

    def mb(us):
        """make_batch, cached on the device: batches are fixed slices of a length-sorted list, so every epoch reuses
        the same ones (only their order is shuffled) and the per-line Python work runs once (the CPU was the limit)"""
        if args.no_batch_cache:
            return make_batch(us, F_, codes, dev, peaks)
        key = tuple(us)
        if key not in mb_cache:
            mb_cache[key] = make_batch(us, F_, codes, dev, peaks)
        return mb_cache[key]
    c1, phon, _, sproj = load_stage1(args.stage1)
    phon, sproj = phon.to(dev).eval(), sproj.to(dev).eval()
    w = Path(args.work); keep = Path(c1['out']) / 'keep_all.txt'
    train = load_split(w / 'render', [w / 'manifests/presets_train.jsonl'], keep, 24000, 256)
    val = load_split(w / 'render', [w / 'manifests/presets_eval.jsonl'], keep, 24000, 256)
    feat_dir = {it.utt: w / 'render' / 'feat' for it in train + val}
    if args.distill:
        assert not (args.clip_style or args.pred_style), '--distill: per-line style inputs not wired for distillation lines'
        extra = [it for it in load_split(w / 'render_distill', [w / 'manifests' / f'{args.distill_manifest}.jsonl'], None, 24000, 256) if it.utt in codes]
        feat_dir.update({it.utt: w / 'render_distill' / 'feat' for it in extra})
        pval = []
        if args.prose_val:
            extra = sorted(extra, key=lambda it: it.utt)       # utt ids are hashes: a fixed, unbiased split
            pval, extra = extra[:args.prose_val], extra[args.prose_val:]
        psteer = []
        if args.adaptive_mix:
            psteer, extra = extra[:1000], extra[1000:]
        if args.distill_frac < 1.0:      # learning curve: a fixed share of the distillation lines (hash order = unbiased)
            extra = sorted(extra, key=lambda it: it.utt)[:int(len(extra) * args.distill_frac)]
        print(f'+ {len(extra)} distillation lines' + (f', {len(pval)} held out as prose val' if pval else ''), flush=True)
        train = train + extra
    else:
        pval, psteer = [], []
    csteer = []
    if args.adaptive_mix:
        assert args.distill, '--adaptive-mix balances corpus and distillation lines'
        cor = sorted([it for it in train if feat_dir[it.utt].parent.name == 'render'], key=lambda it: it.utt)
        csteer = cor[:1000]
        cs_u = {it.utt for it in csteer}
        train = [it for it in train if it.utt not in cs_u]
    corpus_u = {it.utt for it in train + csteer if feat_dir[it.utt].parent.name == 'render'}
    t0 = time.time()
    cs = None
    if args.pred_style:
        from tools.student.train_swapd import utterance_styles
        cs = utterance_styles(train, val, 'pred', phon, sproj, dev, w)
        mu = np.mean(list(cs.values()), 0)
        cs = {u: (v - mu) * 5 for u, v in cs.items()}
    elif args.clip_style:
        cs = {}
        for it in train + val:
            z = packed.load(w / 'render' / 'feat' / f'{it.utt}.npz')
            cs[it.utt] = np.r_[z['style_ref'], z['style_s']].astype(np.float32)
        mu = np.mean(list(cs.values()), 0)
        cs = {u: (v - mu) * 5 for u, v in cs.items()}           # deviations from the mean, ~unit scale
    F_ = segment_features(train + val + pval + psteer + csteer, phon, sproj, dev, clip_style=cs,
                          ext=(args.ext_feats, args.ext_key) if args.ext_feats else None)
    print(f'{len(train)} train / {len(val)} val; segment features in {time.time() - t0:.0f} s', flush=True)
    model = ProsodyLM(F_[train[0].utt][0].shape[1], n_codes, args.d, args.layers, args.hidden, ar=not args.no_ar, prefill=not args.no_prefill,
                      arch=args.arch, delivery_dim=args.delivery_dim, n_peak=n_peak, deliv_dropout=args.deliv_dropout,
                      n_dcodes=dcb['k'] if dcb else 0, dcode_hier=dcb.get('hier') if dcb else None,
                      n_scodes=scb['k'] if scb else 0).to(dev)
    dtarget, dinfo = None, None
    if args.delivery_dim:
        from sklearn.decomposition import PCA
        clip = {it.utt: packed.load(feat_dir[it.utt] / f'{it.utt}.npz')['style_s'].astype(np.float32) for it in train + val + pval + psteer + csteer}
        pre = {u: int(u.rsplit('_p', 1)[1]) for u in clip}
        fit = [it for it in train if it.utt in corpus_u] if args.style_fit == 'corpus' else train
        mean_s = {p: np.mean([clip[it.utt] for it in fit if pre[it.utt] == p], 0) for p in set(pre.values())}
        dev_ = {u: clip[u] - mean_s[pre[u]] for u in clip}
        pca = PCA(args.delivery_dim).fit(np.stack([dev_[it.utt] for it in fit]))
        Z = {u: pca.transform(v[None])[0] for u, v in dev_.items()}
        zs = np.stack([Z[it.utt] for it in fit]).std(0)
        dtarget = {u: (z / zs).astype(np.float32) for u, z in Z.items()}
        dinfo = {'components': pca.components_, 'mean': pca.mean_, 'z_std': zs, 'mean_s': mean_s,
                 'explained': pca.explained_variance_ratio_}
        print(f'delivery target: top {args.delivery_dim} PCs hold {pca.explained_variance_ratio_.sum():.2f} of the within-preset style variance', flush=True)
    print(f'{sum(p.numel() for p in model.parameters()) / 1e3:.0f}k parameters', flush=True)
    crf = WordCRF(n_codes).to(dev) if args.crf else None
    params = list(model.parameters()) + (list(crf.parameters()) if crf is not None else [])
    opt = torch.optim.AdamW(params, lr=args.lr, weight_decay=0.01)
    tr_u = [it.utt for it in train]; va_u = [it.utt for it in val]; pv_u = [it.utt for it in pval]
    tr_c = [u for u in tr_u if u in corpus_u]
    ep_u = lambda e: tr_c if args.distill_until and e > args.distill_until else tr_u
    nb = lambda n: (n + args.batch - 1) // args.batch
    if args.adaptive_mix:      # single-domain batches: one partial batch per domain
        steps = sum(nb(len([u for u in ep_u(e) if u in corpus_u])) + nb(len([u for u in ep_u(e) if u not in corpus_u]))
                    for e in range(1, args.epochs + 1))
    else:
        steps = sum(nb(len(ep_u(e))) for e in range(1, args.epochs + 1))
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, args.lr, total_steps=steps, pct_start=0.05)
    rng = np.random.default_rng(0)
    log = open(out / 'log.jsonl', 'a')
    (out / 'config.json').write_text(json.dumps({**vars(args), 'n_codes': n_codes, 'n_peak': n_peak, 'n_dcodes': dcb['k'] if dcb else 0,
                                               'dcode_hier': dcb.get('hier') if dcb else None, 'in_dim': F_[train[0].utt][0].shape[1]}, indent=1))
    best = 1e9
    W = {'m': {'c': 1.0, 'p': 1.0}, 's': {'c': 1.0, 'p': 1.0}}          # --adaptive-mix weights (term, domain)
    G = {'m': 1.0, 's': 1.0}                                               # --mix-global: whole-term scale
    best_style = -1e9
    W_best = {(t, d): float('inf') for t in 'ms' for d in 'cp'}
    steer = {'c': [it.utt for it in csteer], 'p': [it.utt for it in psteer]}
    gstep = 0

    def steer_losses(uu):
        """-> (melody CE incl. the peak head, style MSE in target units) on a steering set"""
        lm, ls, n, nb = 0.0, 0.0, 0, 0
        with torch.no_grad():
            for i in range(0, len(uu), args.batch):
                us = uu[i:i + args.batch]
                x, y, lens, *yp = mb(us)
                lo, dv, pk = model(x, shifted(y, n_codes), lens, return_peak=True)
                m = y >= 0
                c = F.cross_entropy(lo[m], y[m], reduction='sum').item()
                if pk is not None:
                    mp = yp[0] >= 0
                    c += F.cross_entropy(pk[mp], yp[0][mp], reduction='sum').item()
                lm += c; n += m.sum().item()
                if dv is not None:
                    ls += F.mse_loss(dv, torch.from_numpy(np.stack([dtarget[u] for u in us])).to(dev)).item(); nb += 1
        return lm / max(n, 1), ls / max(nb, 1)

    for epoch in range(1, args.epochs + 1):
        model.train(); te, tl, tn = time.time(), 0.0, 0
        order = sorted(ep_u(epoch), key=lambda u: len(F_[u][1]))
        if args.adaptive_mix:              # single-domain batches, so the per-domain weights apply cleanly
            bl = []
            for dom in (True, False):
                o = [u for u in order if (u in corpus_u) == dom]
                bl += [o[i:i + args.batch] for i in range(0, len(o), args.batch)]
        else:
            bl = [order[i:i + args.batch] for i in range(0, len(order), args.batch)]
        rng.shuffle(bl)
        for us in bl:
            x, y, lens, *yp = mb(us)
            set_scode(model, us, x.shape[1])
            prev = shifted(y, n_codes)
            frac = args.ss * min(1.0, (epoch - 1 + tn / len(bl)) / max(1, args.epochs * 0.7))
            if frac > 0 and model.ar:          # exposure bias: free-running picks drifted (16.7% teacher-fed vs 8.4%)
                with torch.no_grad():
                    own = torch.multinomial(torch.softmax(model(x, prev, lens).reshape(-1, n_codes), -1), 1).view_as(y)
                own_prev = shifted(torch.where(y >= 0, own, y), n_codes)
                swap = (torch.rand_like(prev, dtype=torch.float) < frac) & (prev != n_codes)
                prev = torch.where(swap, own_prev, prev)
            null = dcb is not None and rng.random() < args.dcode_null
            lo, dv, pk = model(x, prev, lens, return_peak=True, dcode=None if (dcb is None or null) else dct(us))
            if crf is not None:
                E, tg, wm, _ = crf.words(lo, y)
                loss = crf.nll(E, tg, wm)
            else:
                loss = F.cross_entropy(lo.reshape(-1, n_codes), y.reshape(-1), ignore_index=-100)
            if pk is not None:
                loss = loss + F.cross_entropy(pk.reshape(-1, n_peak), yp[0].reshape(-1), ignore_index=-100)
            if null:
                tru = dct(us)
                if model.dcode_hier:       # coarse from text; fine given the true coarse
                    Fn = model.dcode_hier[1]
                    loss = loss + args.dcode_w * (F.cross_entropy(model.last_dcode_logits, tru // Fn)
                                                  + F.cross_entropy(model.fine_logits(tru // Fn), tru % Fn))
                else:
                    loss = loss + args.dcode_w * F.cross_entropy(model.last_dcode_logits, tru)
            dom = 'c' if us[0] in corpus_u else 'p'
            if args.adaptive_mix:
                loss = W['m'][dom] * G['m'] * loss
            if dv is not None:
                dt = torch.from_numpy(np.stack([dtarget[u] for u in us])).to(dev)
                loss = loss + (W['s'][dom] * G['s'] if args.adaptive_mix else 1.0) * args.delivery_w * F.mse_loss(dv, dt)
            opt.zero_grad(set_to_none=True); loss.backward()
            torch.nn.utils.clip_grad_norm_(params, 1.0); opt.step(); sched.step()
            tl += loss.item(); tn += 1
            gstep += 1
            if args.adaptive_mix and gstep % args.mix_every == 0:
                model.eval()
                L = {d: steer_losses(steer[d]) for d in 'cp'}
                model.train()
                for ti, t in enumerate('ms'):
                    if t == 's' and dtarget is None:
                        continue
                    for d in 'cp':
                        W_best[t, d] = min(W_best[t, d], L[d][ti])
                    raw = {d: float(np.exp(args.mix_eta * (L[d][ti] - W_best[t, d]) / max(W_best[t, d], 1e-6))) for d in 'cp'}
                    mu = sum(raw.values()) / 2
                    W[t] = {d: float(np.clip(raw[d] / mu, 0.2, 5.0)) for d in 'cp'}
                    if args.mix_global:
                        reg = np.mean([(L[d][ti] - W_best[t, d]) / max(W_best[t, d], 1e-6) for d in 'cp'])
                        G[t] = float(np.clip(np.exp(-args.mix_eta * reg), 0.1, 1.0))
                log.write(json.dumps({'step': gstep, 'epoch': epoch, 'steer': {d: [round(v, 4) for v in L[d]] for d in 'cp'},
                                      'mix': {t: {d: round(v, 3) for d, v in W[t].items()} for t in W},
                                      **({'global': {t: round(v, 3) for t, v in G.items()}} if args.mix_global else {})}) + '\n'); log.flush()
        model.eval()

        def evaluate(uu):
            vl, va, va5, vg, vn = 0.0, 0, 0, 0, 0
            dl_true, dl_null, dce, dacc, d5, dn = 0.0, 0.0, 0.0, 0, 0, 0
            fce, facc = 0.0, 0
            derr, dtot = 0.0, 0.0
            pce, pacc, pn = 0.0, 0, 0
            with torch.no_grad():
                for i in range(0, len(uu), args.batch):
                    us = uu[i:i + args.batch]
                    x, y, lens, *yp = mb(us)
                    set_scode(model, us, x.shape[1])
                    dpred = None
                    if dcb is not None:      # runtime path: the code picked from text; also the true code, and none
                        m0 = y >= 0
                        lo0 = model(x, shifted(y, n_codes), lens)
                        dlo, tru = model.last_dcode_logits, dct(us)
                        if model.dcode_hier:      # coarse metrics; the fine head scored given the true coarse
                            Fn = model.dcode_hier[1]
                            flo = model.fine_logits(tru // Fn)
                            fce += F.cross_entropy(flo, tru % Fn, reduction='sum').item()
                            facc += (flo.argmax(-1) == tru % Fn).sum().item()
                            dpred_h = dlo.argmax(-1) * Fn + model.fine_logits(dlo.argmax(-1)).argmax(-1)
                            tru_c = tru // Fn
                        else:
                            tru_c = tru
                        dce += F.cross_entropy(dlo, tru_c, reduction='sum').item(); dacc += (dlo.argmax(-1) == tru_c).sum().item()
                        d5 += (dlo.topk(min(5, dlo.shape[-1]), -1).indices == tru_c[:, None]).any(-1).sum().item(); dn += len(us)
                        dl_null += F.cross_entropy(lo0[m0], y[m0], reduction='sum').item()
                        lo1 = model(x, shifted(y, n_codes), lens, dcode=tru)
                        dl_true += F.cross_entropy(lo1[m0], y[m0], reduction='sum').item()
                        dpred = dpred_h if model.dcode_hier else dlo.argmax(-1)
                    lo, dv, pk = model(x, shifted(y, n_codes), lens, return_peak=True, dcode=dpred)
                    if pk is not None:
                        mp = yp[0] >= 0
                        pce += F.cross_entropy(pk[mp], yp[0][mp], reduction='sum').item()
                        pacc += (pk.argmax(-1)[mp] == yp[0][mp]).sum().item(); pn += mp.sum().item()
                    if dv is not None:     # R2 of the reconstructed 128-d deviation vs the preset mean (ridge ~0.36)
                        rec_ = (dv.cpu().numpy() * dinfo['z_std']) @ dinfo['components'] + dinfo['mean']
                        tru = np.stack([clip[u] - dinfo['mean_s'][int(u.rsplit('_p', 1)[1])] for u in us])
                        derr += ((rec_ - tru) ** 2).sum(); dtot += (tru ** 2).sum()
                    m = y >= 0
                    vl += F.cross_entropy(lo[m], y[m], reduction='sum').item()
                    va += (lo.argmax(-1)[m] == y[m]).sum().item()
                    va5 += (lo.topk(5, -1).indices == y[..., None]).any(-1)[m].sum().item()
                    if crf is not None:                                                  # joint Viterbi
                        E, tg, wm, idx = crf.words(lo, y)
                        pv = crf.viterbi(E, wm)
                        vg += sum((pv[i, :len(ix)] == y[i, ix]).sum().item() for i, ix in enumerate(idx))
                    else:
                        vg += (model.decode(x, lens=lens)[m] == y[m]).sum().item()           # free-running greedy
                    vn += m.sum().item()
            return {'val_ce': round(vl / vn, 4), 'val_acc': round(va / vn, 4), 'val_top5': round(va5 / vn, 4),
                    'val_greedy_acc': round(vg / vn, 4),
                    **({'peak_ce': round(pce / pn, 4), 'peak_acc': round(pacc / pn, 4)} if pn else {}),
                    **({'delivery_r2': round(float(1 - derr / dtot), 3)} if dtot else {}),
                    **({'val_ce_true_dcode': round(dl_true / vn, 4), 'val_ce_no_dcode': round(dl_null / vn, 4),
                        'dcode_ce': round(dce / dn, 4), 'dcode_acc': round(dacc / dn, 4), 'dcode_top5': round(d5 / dn, 4),
                        **({'fine_ce': round(fce / dn, 4), 'fine_acc': round(facc / dn, 4)} if model.dcode_hier else {})} if dn else {})}

        rec = {'epoch': epoch, 'sec': round(time.time() - te, 1), 'train_ce': round(tl / tn, 4), **evaluate(va_u),
               **({f'prose_{k}': v for k, v in evaluate(pv_u).items()} if pv_u else {})}
        log.write(json.dumps(rec) + '\n'); log.flush()
        print(rec, flush=True)
        state = {'model': model.state_dict(), 'config': json.loads((out / 'config.json').read_text()), 'epoch': epoch, 'val': rec,
                 'delivery': dinfo, 'crf': crf.state_dict() if crf is not None else None}
        torch.save(state, out / 'latest.pt')
        if rec.get('delivery_r2', -1e9) > best_style:      # the style head peaks earlier than the codes: its own best
            best_style = rec['delivery_r2']; torch.save(state, out / 'best_style.pt')
        if rec['val_ce'] < best:
            best = rec['val_ce']; torch.save(state, out / 'best.pt')


if __name__ == '__main__':
    main()
