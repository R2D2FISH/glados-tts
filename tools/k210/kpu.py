"""K210 KPU model: quantization (nncase 0.2 formulas), AI SRAM layout, a bit-exact simulator and the
12-word layer encoding, for our own bare-metal runtime (glados-k210, `k210::kpu`). No kmodel.

Reference: ~/hdd/machine-learning/tts/k210/ref/KPU_RECIPE.md (SDK kpu.h + nncase v0.2.0-beta4).
Address fields in encoded layers (BN table, activation table, weights) hold offsets into the layer
blob; the runtime adds the blob's KPU address (uncached alias, = cached address - 0x4000_0000).

    python -m tools.k210.kpu selftest OUT.bin     # random layers + golden outputs for the board test
    python -m tools.k210.kpu chaintest OUT.bin    # a random F0Net-shaped chain, time-folded
"""
import math
import struct
import sys
from dataclasses import dataclass, field
from typing import List, Tuple

import numpy as np

LINE = 64
WEIGHT_LOAD_LIMIT = 30 * 1024
LOAD_ALIGN = 8              # each weight load must be a whole number of 64-bit words (board-checked)


# ---------------------------------------------------------------- AI SRAM layout

def layout(w: int) -> Tuple[int, int, int]:
    """(channels per 64-byte line, lines per row, byte pitch between grouped channels)."""
    if w <= 16:
        return 4, 1, 16
    if w <= 32:
        return 2, 1, 32
    return 1, math.ceil(w / LINE), LINE


def map_lines(c: int, h: int, w: int) -> int:
    groups, row_len, _ = layout(w)
    per_line = min(c, groups)
    return row_len * h * math.ceil(c / per_line)


def _offsets(c: int, h: int, w: int) -> np.ndarray:
    groups, row_len, pitch = layout(w)
    ci, yi, xi = np.meshgrid(np.arange(c), np.arange(h), np.arange(w), indexing='ij')
    return (ci // groups) * row_len * h * LINE + (ci % groups) * pitch + yi * row_len * LINE + xi


def pack(x: np.ndarray) -> bytes:
    """u8 [C, H, W] -> AI SRAM image (whole lines, padding bytes zero)."""
    c, h, w = x.shape
    buf = np.zeros(map_lines(c, h, w) * LINE, np.uint8)
    buf[_offsets(c, h, w)] = x
    return buf.tobytes()


def unpack(buf: bytes, c: int, h: int, w: int) -> np.ndarray:
    return np.frombuffer(buf, np.uint8)[_offsets(c, h, w)]


def valid_mask(c: int, h: int, w: int) -> bytes:
    m = np.zeros(map_lines(c, h, w) * LINE, np.uint8)
    m[_offsets(c, h, w)] = 1
    return m.tobytes()


# ---------------------------------------------------------------- quantization (nncase 0.2)

@dataclass
class QParam:
    scale: float
    zp: int

    def q(self, f):
        return np.clip(np.round(f * self.scale + self.zp), 0, 255).astype(np.uint8)

    def dq(self, q):
        return (q.astype(np.float64) - self.zp) / self.scale


def fixup_range(lo: float, hi: float) -> Tuple[float, float]:
    lo, hi = max(lo, -1e3), min(hi, 1e3)
    span = hi - lo
    if span == 0:
        span = 0.1
    elif span < 0.01:
        span = 0.01
    hi = lo + span
    return min(lo, 0.0), max(hi, 0.0)


def quant_param(lo: float, hi: float, bits: int = 8) -> QParam:
    lo, hi = fixup_range(lo, hi)
    scale = (2 ** bits - 1) / (hi - lo)
    return QParam(scale, int(round(-lo * scale)))


def fixed_mul(value: float, max_bits: int, max_shift: int, signed: bool = True) -> Tuple[int, int, float]:
    """value ~= mul * 2**-shift; returns (rounded mul, shift, unrounded mul)."""
    bits = max_bits - 1 if signed else max_bits
    if abs(value) > 1:
        m, e = math.frexp(value)
        shift = min(max_shift, bits - e)
        mul = m * 2.0 ** (shift + e)
    elif value == 0:
        return 0, 0, 0.0
    else:
        m, e = math.frexp(value)
        shift = min(max_shift + e, bits)
        mul = m * 2.0 ** shift
        shift -= e
    return int(round(mul)), shift, mul


# ---------------------------------------------------------------- layer

@dataclass
class Layer:
    kernel: int                 # 1 or 3
    depthwise: bool
    c_in: int
    c_out: int
    h: int
    w: int
    weights: np.ndarray         # u8 [oc, ic (1 if depthwise), k, k]
    arg_x: int
    arg_w: int
    arg_add: int
    pad_value: int
    bn_mul: np.ndarray          # int64 [oc]
    bn_shift: np.ndarray
    bn_add: np.ndarray
    act: List[Tuple[int, int, int, int]]   # 16 x (start_x, mul, shift, bias)
    act_in_scale: float = 1.0   # BN output = float pre-activation * act_in_scale
    src: int = 0                # input map, in 64-byte lines
    dst: int = 0
    shr_x: int = 0
    shr_w: int = 0


def _banker_shift(v: np.ndarray, shift: np.ndarray) -> np.ndarray:
    """nncase carry_shift<int64, true> (round half to even on the magnitude bits, sign quirk kept)."""
    out = v.copy()
    pos = shift > 0
    s = shift[pos].astype(np.int64)
    val = v[pos]
    integral = val >> s
    frac = val & ((np.int64(1) << s) - 1)
    sign = np.where(val < 0, -1, 1)
    half = np.int64(1) << (s - 1)
    res = np.where(frac < half, integral,
                   np.where(frac > half, integral + sign, np.where(integral & 1, integral + sign, integral)))
    out[pos] = res
    return out


def _windows(xp: np.ndarray, k: int, H: int, W: int):
    for ky in range(k):
        for kx in range(k):
            yield ky, kx, xp[:, ky:ky + H, kx:kx + W]


def simulate(L: Layer, x: np.ndarray, bn_out: bool = False) -> np.ndarray:
    """u8 [C_in, H, W] -> u8 [C_out, H, W], following nncase's k210 kernels (no pooling).
    bn_out: return the int64 BN stage output (pre-activation * L.act_in_scale) instead."""
    k, p = L.kernel, L.kernel // 2
    xp = np.pad(x.astype(np.int64), ((0, 0), (p, p), (p, p)), constant_values=L.pad_value)
    wt = L.weights.astype(np.int64)
    H, W = x.shape[1:]
    value = np.zeros((L.c_out, H, W), np.int64)
    sum_x = np.zeros((L.c_out if L.depthwise else 1, H, W), np.int64)
    for ky, kx, win in _windows(xp, k, H, W):
        if L.depthwise:
            value += wt[:, 0, ky, kx, None, None] * win
            sum_x += win
        else:
            value += np.einsum('oi,ihw->ohw', wt[:, :, ky, kx], win)
            sum_x += win.sum(0, keepdims=True)
    sum_w = wt.reshape(L.c_out, -1).sum(1)[:, None, None]
    g_ic = 1 if L.depthwise else L.c_in
    acc = value + ((L.arg_x * sum_x) >> L.shr_x) + ((L.arg_w * sum_w) >> L.shr_w) + L.arg_add * g_ic
    v = ((acc * L.bn_mul[:, None, None]) >> L.bn_shift[:, None, None]) + L.bn_add[:, None, None]
    if bn_out:
        return v
    tab = np.array(L.act, np.int64)                           # [16, (start_x, mul, shift, bias)]
    # highest i with v >= start_x[i]: the board's rule (nncase's simulator uses v > start_x[i], which
    # differs when v lands exactly on a segment start)
    seg = np.clip(np.searchsorted(tab[:, 0], v, side='right') - 1, 0, 15)
    out = _banker_shift((v - tab[seg, 0]) * tab[seg, 1], tab[seg, 2]) + tab[seg, 3]
    return np.clip(out, 0, 255).astype(np.uint8)


# ---------------------------------------------------------------- encoding

def _s(v: int, bits: int) -> int:
    return v & ((1 << bits) - 1)


def encode(L: Layer, blob: bytearray) -> List[int]:
    """12 layer words; appends BN table, activation table and weights to `blob` (256-aligned)."""
    def put(data: bytes) -> int:
        while len(blob) % 256:
            blob.append(0)
        off = len(blob)
        blob.extend(data)
        return off

    bn = b''.join(struct.pack('<Q', _s(int(m), 24) | _s(int(a), 32) << 24 | (int(s) & 0xf) << 56)
                  for m, a, s in zip(L.bn_mul, L.bn_add, L.bn_shift))
    act = b''.join(struct.pack('<Q', (sh & 0xff) | _s(mul, 16) << 8 | _s(st, 36) << 24) for st, mul, sh, _ in L.act)
    act += bytes(b for *_, b in L.act[:8]) + bytes(b for *_, b in L.act[8:])
    bn_off, act_off, w_off = put(bn), put(act), put(L.weights.astype(np.uint8).tobytes())

    f = L.kernel
    if L.depthwise:
        para_size, load_time, coef = L.c_out * f * f, 0, L.c_out - 1
    else:
        one = f * f * L.c_in
        per_load = min(L.c_out, WEIGHT_LOAD_LIMIT // one)
        # nncase 0.2 packs the most channels that fit; with an odd channel count the next load then
        # starts mid-word and its channels come out wrong (195 -> 256 on the board)
        while per_load < L.c_out and (per_load * one) % LOAD_ALIGN:
            per_load -= 1
        para_size, load_time, coef = one * per_load, math.ceil(L.c_out / per_load) - 1, per_load - 1
        assert load_time < 64, 'load_time is 6 bits'
    gi, rli, _ = layout(L.w)
    go, rlo, _ = layout(L.w)
    words = [
        1 | (int(L.depthwise) << 3),
        L.src | (L.dst << 32),
        (L.c_in - 1) | (L.c_out - 1) << 32 | coef << 48,
        (L.w - 1) | (L.h - 1) << 10 | (L.w - 1) << 32 | (L.h - 1) << 42,
        (1 if f == 3 else 0) | 1 << 10 | 15 << 16 | (L.pad_value & 0xff) << 24 | bn_off << 32,
        1 | load_time << 1 | para_size << 15 | w_off << 32,
        0,
        (rli * L.h) | rli << 16 | gi << 28 | 1 << 31 | act_off << 32,
        (rlo * L.h) | rlo << 16 | go << 20,
        (L.shr_w & 0xf) | (L.shr_x & 0xf) << 4 | _s(L.arg_w, 24) << 8 | _s(L.arg_x, 24) << 32,
        _s(L.arg_add, 40),
        (L.w * L.h - 1) << 16 | (L.w * L.h * L.c_out - 1) << 32,
    ]
    return words


# ---------------------------------------------------------------- float -> KPU layer

def act_table(fn, xf_min: float, xf_max: float, act_in_scale: float, zq: QParam, kinks=()) -> List[Tuple[int, int, int, int]]:
    """15 linear segments over [xf_min, xf_max] (exact for piecewise-linear fn with breakpoints in
    `kinks`), plus nncase's fixed segment 0."""
    starts = list(np.linspace(xf_min, xf_max, 15 - len([k for k in kinks if xf_min < k < xf_max]), endpoint=False))
    starts = sorted(set(starts) | {k for k in kinks if xf_min < k < xf_max})[:15]
    ends = starts[1:] + [xf_max]
    zq_scale = act_in_scale / zq.scale
    table = [(-(1 << 35), 0, 0, 0)]
    for a, b in zip(starts, ends):
        slope = (fn(b) - fn(a)) / (b - a) if b > a else 0.0
        mul, shift, _ = fixed_mul(slope / zq_scale, 16, 20, True)
        bias = int(np.clip(round(fn(a) * zq.scale + zq.zp), 0, 255))
        table.append((int(round(a * act_in_scale)), mul, shift, bias))
    while len(table) < 16:                                     # pad: repeat the last segment further right
        st, mul, sh, b = table[-1]
        table.append((st + 1, mul, sh, b))
    return table


def from_float(w: np.ndarray, b: np.ndarray, depthwise: bool, h: int, w_: int, in_range, out_range, post_range,
               fn=lambda x: x, kinks=()) -> Tuple[Layer, QParam, QParam]:
    """Quantize a float conv (weights [oc, ic|1, k, k], bias [oc]) the nncase 0.2 way.
    Ranges: input activations (or the previous layer's output QParam), conv output (pre-activation),
    activation output. Returns (layer, iq, zq)."""
    oc, k = w.shape[0], w.shape[-1]
    iq = in_range if isinstance(in_range, QParam) else quant_param(*in_range)
    yq = quant_param(*out_range)
    zq = quant_param(*post_range)
    # Weights: per-channel symmetric around a shared zero point of 128 (the KPU has one arg_x for the
    # layer but a per-channel BN multiplier, which absorbs each channel's scale). Diverges from nncase
    # 0.2's per-channel "stretch" toward a global range, which divides by zero for one-signed channels
    # and wastes codes on lopsided ones.
    wzp = 128
    amax = np.maximum(np.abs(w.reshape(oc, -1)).max(1), 1e-8)
    w_scale = 127.0 / amax                                    # per output channel
    qw = np.clip(np.round(w * w_scale[:, None, None, None]) + wzp, 1, 255).astype(np.uint8)
    # acc (int) ~= float_acc * iq.scale * w_scale[o]; BN maps it to float_preact * s_act_in
    ch = yq.scale / (iq.scale * w_scale)
    _, sh, _ = fixed_mul(float(ch.max()), 22, 255, True)
    up = max(sh - 15, 0)                                      # BN shift is 4 bits: move the rest into the act stage
    post_mul = 2.0 ** up
    s_act_in = yq.scale * post_mul
    bn_mul, bn_sh, bn_add = np.zeros(oc, np.int64), np.zeros(oc, np.int64), np.zeros(oc, np.int64)
    for o in range(oc):
        cm, cs, _ = fixed_mul(float(ch[o] * post_mul), 22, 15, True)
        bn_mul[o], bn_sh[o], bn_add[o] = cm, cs, int(round(b[o] * s_act_in))
    xf_min = (0 - yq.zp) / yq.scale
    xf_max = (255 - yq.zp) / yq.scale
    L = Layer(kernel=k, depthwise=depthwise, c_in=oc if depthwise else w.shape[1], c_out=oc, h=h, w=w_, weights=qw,
              arg_x=-wzp, arg_w=-iq.zp, arg_add=k * k * wzp * iq.zp, pad_value=iq.zp,
              bn_mul=bn_mul, bn_shift=bn_sh, bn_add=bn_add, act=act_table(fn, xf_min, xf_max, s_act_in, zq, kinks),
              act_in_scale=s_act_in)
    return L, iq, zq


def float_conv(x: np.ndarray, w: np.ndarray, b: np.ndarray, depthwise: bool) -> np.ndarray:
    k, p = w.shape[-1], w.shape[-1] // 2
    xp = np.pad(x, ((0, 0), (p, p), (p, p)))
    C, H, W = x.shape
    out = np.zeros((w.shape[0], H, W))
    for o in range(w.shape[0]):
        ics = [o] if depthwise else range(C)
        for j, ic in enumerate(ics):
            for ky in range(k):
                for kx in range(k):
                    out[o] += w[o, 0 if depthwise else ic, ky, kx] * xp[ic, ky:ky + H, kx:kx + W]
        out[o] += b[o]
    return out


# ---------------------------------------------------------------- chains of layers (1-D nets)

@dataclass
class FloatLayer:
    """A float conv for the KPU: weights [oc, ic|1, k, k] (2-D kernel), bias [oc], activation."""
    w: np.ndarray
    b: np.ndarray
    depthwise: bool = False
    act: str = 'none'           # 'none' | 'leaky' (slope 0.1)


ACTS = {'none': (lambda v: v, ()), 'leaky': (lambda v: np.where(v > 0, v, 0.1 * v), (0.0,))}


def time_kernel(w1d: np.ndarray) -> np.ndarray:
    """Conv1d weights [oc, ic, k] -> 2-D [oc, ic, k, k] with only the middle row set: a 1-D conv along
    the image rows (time is folded into rows, see fold_time)."""
    oc, ic, k = w1d.shape
    w = np.zeros((oc, ic, k, k), w1d.dtype)
    w[:, :, k // 2, :] = w1d
    return w


def fold_rows(T: int, W: int, halo: int) -> int:
    return max(4, 1 + max(0, math.ceil((T - W) / (W - 2 * halo))))


def fold_time(x: np.ndarray, W: int, halo: int) -> np.ndarray:
    """[C, T] -> [C, H, W]: row y holds frames [y*S, y*S + W), S = W - 2*halo, zero past the end.
    `halo` = number of 3-tap layers: each row's outer `halo` columns are only context, so rows never
    need to see each other (the 3x3 kernels have zero top/bottom rows). Row 0's left edge is the
    utterance start, where the KPU's padding equals PyTorch's zero padding."""
    C, T = x.shape
    S = W - 2 * halo
    H = fold_rows(T, W, halo)
    xp = np.zeros((C, (H - 1) * S + W), x.dtype)
    xp[:, :T] = x
    idx = np.arange(H)[:, None] * S + np.arange(W)[None, :]
    return xp[:, idx]


def unfold_time(y: np.ndarray, T: int, halo: int) -> np.ndarray:
    """Inverse of fold_time on a net output: [C, H, W] -> [C, T], each frame from the row where its
    whole receptive field lies inside (the last row's right edge is the padded end, so all of it)."""
    W = y.shape[2]
    S = W - 2 * halo
    t = np.arange(T)
    row = np.minimum(np.where(t < S + halo, 0, (t - halo) // S), y.shape[1] - 1)
    return y[:, row, t - row * S]


def float_layer(fl: FloatLayer, x: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """[C, H, W] float -> (pre-activation, post-activation)."""
    k, p = fl.w.shape[-1], fl.w.shape[-1] // 2
    xp = np.pad(x, ((0, 0), (p, p), (p, p)))
    H, W = x.shape[1:]
    pre = np.zeros((fl.w.shape[0], H, W))
    for ky, kx, win in _windows(xp, k, H, W):
        if fl.depthwise:
            pre += fl.w[:, 0, ky, kx, None, None] * win
        else:
            pre += np.einsum('oi,ihw->ohw', fl.w[:, :, ky, kx], win)
    pre += fl.b[:, None, None]
    return pre, ACTS[fl.act][0](pre)


def equalize_chain(fls: List[FloatLayer], calib: List[np.ndarray], alpha: float = 0.5, pct: float = 99.99) -> List[FloatLayer]:
    """Cross-layer equalization: per-tensor int8 activations starve small channels when a few are
    large, so rescale every channel between two layers (producer row / s, consumer column * s; exact
    in float because 'none' and leaky ReLU commute with positive scales). Into a depthwise consumer
    the channels are fully equalized (its weights are quantized per channel anyway); into a dense
    consumer by (range ratio)**alpha, which trades activation against weight resolution."""
    fls = [FloatLayer(fl.w.copy(), fl.b.copy(), fl.depthwise, fl.act) for fl in fls]
    acts, xs = [], calib
    for fl in fls[:-1]:
        xs = [float_layer(fl, x)[1] for x in xs]
        v = np.concatenate([x.reshape(x.shape[0], -1) for x in xs], 1)
        acts.append(np.percentile(np.abs(v), pct, axis=1))
    for i, r in enumerate(acts):
        r = np.maximum(r, r.max() * 1e-3)
        cons = fls[i + 1]
        s = r / r.max() if cons.depthwise else (r / r.max()) ** alpha
        fls[i].w /= s[:, None, None, None]
        fls[i].b /= s
        if cons.depthwise:
            cons.w *= s[:, None, None, None]
        else:
            cons.w *= s[None, :, None, None]
    return fls


@dataclass
class Chain:
    layers: List[Layer]
    iq: QParam                  # input quantization
    zq: QParam                  # output quantization
    h: int
    w: int
    blob: bytes = b''
    words: List[List[int]] = field(default_factory=list)

    def run(self, xq: np.ndarray) -> np.ndarray:
        for L in self.layers:
            xq = simulate(L, xq)
        return xq

    @property
    def src(self) -> int:
        return self.layers[0].src

    @property
    def dst(self) -> int:
        return self.layers[-1].dst


def compile_chain(fls: List[FloatLayer], calib: List[np.ndarray], h: int, w: int, pct: float = 100.0,
                  bias_correct: bool = True, post_ranges=None) -> Chain:
    """Quantize a plain chain of convs on [C, h, w] maps (calibration maps any size), allocate AI SRAM
    (input at line 0, outputs ping-pong between two regions) and encode it into one blob.
    `pct`: percentile of |activation| used for the ranges (100 = min/max). `bias_correct`: after each
    layer, run the int8 chain so far on the calibration maps and remove each channel's mean
    pre-activation error against the float net from its BN add (rounding of weights, biases and
    shifts otherwise accumulates into a steady offset). `post_ranges`: per layer, an activation-output (lo, hi) to use
    instead of the calibration's (None entries calibrate), e.g. the ranges a quantization-aware run learned. With
    post_ranges, the calibration activations are also quantized between layers (to each layer's output QParam), so
    ranges and bias correction follow the network as it trained: a QAT net need not work unquantized."""
    def rng(arrs):
        v = np.concatenate([a.ravel() for a in arrs])
        if pct >= 100:
            return float(v.min()), float(v.max())
        return float(np.percentile(v, 100 - pct)), float(np.percentile(v, pct))

    layers, xs = [], calib
    iq = quant_param(*rng(xs))
    q = iq
    xqs = [iq.q(x) for x in xs]
    for fl in fls:
        outs = [float_layer(fl, x) for x in xs]
        fn, kinks = ACTS[fl.act]
        post = post_ranges[len(layers)] if post_ranges is not None and post_ranges[len(layers)] is not None else rng([o[1] for o in outs])
        L, _, q = from_float(fl.w, fl.b, fl.depthwise, h, w, q, rng([o[0] for o in outs]),
                             post, fn=lambda v, fn=fn: float(fn(np.float64(v))), kinks=kinks)
        L.oq = q                                              # output quantization (diagnostics)
        if bias_correct:
            err = sum((simulate(L, xq, bn_out=True) / L.act_in_scale - o[0]).sum((1, 2)) for xq, o in zip(xqs, outs))
            err /= sum(o[0][0].size for o in outs)
            L.bn_add = L.bn_add - np.round(err * L.act_in_scale).astype(np.int64)
        layers.append(L)
        xs = [o[1] for o in outs] if post_ranges is None else [q.dq(q.q(o[1])) for o in outs]
        xqs = [simulate(L, xq) for xq in xqs]
    sizes = [map_lines(L.c_in, h, w) for L in layers] + [map_lines(layers[-1].c_out, h, w)]
    region = max(sizes)
    for i, L in enumerate(layers):                            # src of layer i = dst of layer i-1
        L.src = 0 if i == 0 else layers[i - 1].dst
        L.dst = region if L.src == 0 else 0
    if 2 * region > 32768:
        raise ValueError(f'maps need {2 * region} lines > 32768 (2 MiB AI SRAM)')
    blob = bytearray()
    words = [encode(L, blob) for L in layers]
    return Chain(layers, iq, q, h, w, bytes(blob), words)


def write_chain_bundle(path: str, chain: Chain, cases: List[Tuple[str, np.ndarray]]):
    """Board test bundle (glados-k210/kpunet): 'KPN2', n_layers, n_cases, blob length, src/dst lines,
    c_in, c_out, compiled height, width; layer words; blob (padded to 8); per case (any height up to
    the compiled one, the runtime patches it in): name[44], height, input map image, golden output as
    the compact C*H*W stream the last layer's DMA delivers (padded to 8)."""
    L0, Ln = chain.layers[0], chain.layers[-1]
    pad8 = lambda b: b + bytes(-len(b) % 8)
    out = bytearray(b'KPN2' + struct.pack('<9I', len(chain.layers), len(cases), len(chain.blob), chain.src, chain.dst,
                                          L0.c_in, Ln.c_out, chain.h, chain.w))
    for wd in chain.words:
        out += struct.pack('<12Q', *wd)
    out += pad8(chain.blob)
    for name, xq in cases:
        assert xq.shape[1] <= chain.h and xq.shape[2] == chain.w
        nm = name.encode()[:43]
        out += nm + bytes(44 - len(nm)) + struct.pack('<I', xq.shape[1]) + pack(xq) + pad8(chain.run(xq).tobytes())
    with open(path, 'wb') as f:
        f.write(out)
    return len(out)


def chain_selftest(path: str, seed: int = 1):
    """A random 1-D net shaped like F0Net (1x1 in, depthwise k3 + 1x1 blocks, 1x1 out), time-folded."""
    rng = np.random.default_rng(seed)
    C_in, ch, T, W, blocks = 24, 32, 300, 64, 3
    def lin(oc, ic, k=1):
        return rng.standard_normal((oc, ic, k)) / math.sqrt(ic * k)
    fls = [FloatLayer(lin(ch, C_in)[..., None], rng.standard_normal(ch) * 0.1)]
    for _ in range(blocks):
        fls.append(FloatLayer(time_kernel(rng.standard_normal((ch, 1, 3)) / math.sqrt(3)), rng.standard_normal(ch) * 0.1, True, 'leaky'))
        fls.append(FloatLayer(lin(ch, ch)[..., None], rng.standard_normal(ch) * 0.1, False, 'leaky'))
    fls.append(FloatLayer(lin(3, ch)[..., None], np.zeros(3)))
    xs = [fold_time(rng.standard_normal((C_in, T)), W, blocks) for _ in range(2)]
    ch_ = compile_chain(fls, xs, xs[0].shape[1], W)
    ref = xs[0]
    for fl in fls:
        ref = float_layer(fl, ref)[1]
    got = ch_.zq.dq(ch_.run(ch_.iq.q(xs[0])))
    err = np.abs(unfold_time(got, T, blocks) - unfold_time(ref, T, blocks)).max() * ch_.zq.scale
    print(f'chain: {len(fls)} layers, {xs[0].shape[1]}x{W} map, blob {len(ch_.blob)} B, sim vs float max err {err:.1f} LSB')
    n = write_chain_bundle(path, ch_, [(f'random {i}', ch_.iq.q(x)) for i, x in enumerate(xs)])
    print(f'wrote {path}: {n} bytes')


# ---------------------------------------------------------------- board self-test bundle

def leaky(x):
    return np.where(x > 0, x, 0.1 * x)


def _case(rng, k, dw, c_in, c_out, h, w):
    """One random float conv + leaky ReLU, quantized; returns (layer, x_u8, golden_u8, float ref, zq)."""
    x = rng.standard_normal((c_in, h, w))
    wt = rng.standard_normal((c_out, 1 if dw else c_in, k, k)) / math.sqrt(k * k * (1 if dw else c_in))
    bias = rng.standard_normal(c_out) * 0.1
    pre = float_conv(x, wt, bias, dw)
    post = leaky(pre)
    L, iq, zq = from_float(wt, bias, dw, h, w, (x.min(), x.max()), (pre.min(), pre.max()), (post.min(), post.max()),
                           fn=lambda v: float(leaky(np.float64(v))), kinks=(0.0,))
    L.src, L.dst = 0, map_lines(c_in, h, w)
    xq = iq.q(x)
    return L, xq, simulate(L, xq), post, zq


def selftest(path: str, seed: int = 0):
    rng = np.random.default_rng(seed)
    cases = [  # name, kernel, depthwise, c_in, c_out, h, w
        ('conv3x3 8->8, 4x32', 3, False, 8, 8, 4, 32),
        ('depthwise3x3 16, 4x64', 3, True, 16, 16, 4, 64),
        ('conv1x1 16->24, 4x100', 1, False, 16, 24, 4, 100),
        ('conv3x3 64->64 2 loads, 4x64', 3, False, 64, 64, 4, 64),
        ('conv3x3 16->16, 8x16', 3, False, 16, 16, 8, 16),
    ]
    out = bytearray(b'KPT1' + struct.pack('<I', len(cases)))
    for name, k, dw, ci, co, h, w in cases:
        L, xq, golden, ref, zq = _case(rng, k, dw, ci, co, h, w)
        blob = bytearray()
        words = encode(L, blob)
        in_img, gold_img, mask = pack(xq), pack(golden), valid_mask(co, h, w)
        err = np.abs(zq.dq(golden) - ref).max() * zq.scale
        print(f'{name}: {len(blob)} B blob, sim vs float max err {err:.1f} LSB')
        nm = name.encode()[:47]
        out += struct.pack('<48s6I', nm + bytes(48 - len(nm)), L.src, len(in_img) // LINE, L.dst, len(gold_img) // LINE, len(blob), 0)
        out += struct.pack('<12Q', *words) + bytes(blob) + in_img + gold_img + mask
    with open(path, 'wb') as f:
        f.write(out)
    print(f'wrote {path}: {len(out)} bytes, {len(cases)} cases')


if __name__ == '__main__':
    if sys.argv[1] == 'selftest':
        selftest(sys.argv[2])
    elif sys.argv[1] == 'chaintest':
        chain_selftest(sys.argv[2])
