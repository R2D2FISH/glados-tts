"""K210 KPU model: quantization (nncase 0.2 formulas), AI SRAM layout, a bit-exact simulator and the
12-word layer encoding, for our own bare-metal runtime (glados-k210, `k210::kpu`). No kmodel.

Reference: ~/hdd/machine-learning/tts/k210/ref/KPU_RECIPE.md (SDK kpu.h + nncase v0.2.0-beta4).
Address fields in encoded layers (BN table, activation table, weights) hold offsets into the layer
blob; the runtime adds the blob's KPU address (uncached alias, = cached address - 0x4000_0000).

    python -m tools.k210.kpu selftest OUT.bin     # random layers + golden outputs for the board test
"""
import math
import struct
import sys
from dataclasses import dataclass, field
from typing import List, Tuple

import numpy as np

LINE = 64
WEIGHT_LOAD_LIMIT = 30 * 1024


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


def simulate(L: Layer, x: np.ndarray) -> np.ndarray:
    """u8 [C_in, H, W] -> u8 [C_out, H, W], following nncase's k210 kernels (no pooling)."""
    k, p = L.kernel, L.kernel // 2
    xp = np.pad(x.astype(np.int64), ((0, 0), (p, p), (p, p)), constant_values=L.pad_value)
    wt = L.weights.astype(np.int64)
    H, W = L.h, L.w
    acc = np.zeros((L.c_out, H, W), np.int64)
    for oc in range(L.c_out):
        ics = [oc] if L.depthwise else range(L.c_in)
        value = np.zeros((H, W), np.int64)
        sum_x = np.zeros((H, W), np.int64)
        sum_w = 0
        for j, ic in enumerate(ics):
            wk = wt[oc, 0 if L.depthwise else ic]
            for ky in range(k):
                for kx in range(k):
                    win = xp[ic, ky:ky + H, kx:kx + W]
                    value += win * wk[ky, kx]
                    sum_x += win
                    sum_w += wk[ky, kx]
        g_ic = 1 if L.depthwise else L.c_in
        acc[oc] = value + ((L.arg_x * sum_x) >> L.shr_x) + ((L.arg_w * sum_w) >> L.shr_w) + L.arg_add * g_ic
    out = np.zeros_like(acc)
    starts = np.array([a[0] for a in L.act], np.int64)
    for oc in range(L.c_out):
        v = ((acc[oc] * L.bn_mul[oc]) >> L.bn_shift[oc]) + L.bn_add[oc]
        seg = np.searchsorted(starts, v, side='left') - 1       # highest i with v > start_x[i]
        seg = np.clip(seg, 0, 15)
        st = starts[seg]
        mul = np.array([a[1] for a in L.act], np.int64)[seg]
        sh = np.array([a[2] for a in L.act], np.int64)[seg]
        bias = np.array([a[3] for a in L.act], np.int64)[seg]
        out[oc] = _banker_shift((v - st) * mul, sh) + bias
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
        if per_load < L.c_out:
            # Diverges from nncase (which packs the most channels that fit): every weight load starts
            # 256-byte aligned. Conservative; the board failures seen while adding this turned out to
            # be a cache bug, so whether the KPU needs it is untested.
            while per_load > 1 and (per_load * one) % 256:
                per_load -= 1
        para_size, load_time, coef = one * per_load, math.ceil(L.c_out / per_load) - 1, per_load - 1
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
    Ranges: input activations, conv output (pre-activation), activation output. Returns (layer, iq, zq)."""
    oc, k = w.shape[0], w.shape[-1]
    iq = quant_param(*in_range)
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
              bn_mul=bn_mul, bn_shift=bn_sh, bn_add=bn_add, act=act_table(fn, xf_min, xf_max, s_act_in, zq, kinks))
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
