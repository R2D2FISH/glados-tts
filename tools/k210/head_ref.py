"""Reference for the K210 head (glados-k210/headrun), in plain numpy and the device's order of operations: reads
head_export.py's files, renders each line, and compares with the PyTorch audio stored in it. Port this, not
model.py. Optional second argument: a directory of device outputs (OUTn.RAW, int16) to compare as well.

    python -m tools.k210.head_ref EXPORT_DIR [DEVICE_DIR]
"""
import struct
import sys
from pathlib import Path

import numpy as np

NFFT = 512


def read_head(p):
    b = p.read_bytes(); magic, ch, bins, up = struct.unpack_from('<4I', b); o = 16
    f = lambda n: np.frombuffer(b, '<f4', n, o)
    dw = dwb = None
    if up > 1:
        dw = f(ch * 3).reshape(ch, 3); o += ch * 12; dwb = f(ch); o += ch * 4
    w = f(4 * bins * ch).reshape(4 * bins, ch); o += 4 * bins * ch * 4; wb = f(4 * bins)
    return ch, bins, up, dw, dwb, w, wb


def read_line(p, ch, bins, up):
    b = p.read_bytes(); magic, T, hop, sr = struct.unpack_from('<4I', b); o = 16
    T2 = up * (T - 1) + 1; L = (T - 1) * hop
    def take(dt, n):
        nonlocal o
        a = np.frombuffer(b, dt, n, o); o += n * np.dtype(dt).itemsize; return a
    feats = take('<f4', T * ch).reshape(T, ch); f0e = take('<f4', 3 * T).reshape(3, T)
    ph = take('<f4', T2 * bins).reshape(T2, bins); ref = take('<i2', L)
    return T, hop, sr, feats, f0e, ph, ref


def up_frames(x, up):                      # [T, C] -> [up (T - 1) + 1, C], linear, frame centres kept
    T = x.shape[0]; T2 = up * (T - 1) + 1
    pos = np.arange(T2, dtype=np.float32) * np.float32((T - 1) / (T2 - 1))
    i0 = np.minimum(pos.astype(np.int64), T - 2); a = (pos - i0).astype(np.float32)[:, None]
    return ((1 - a) * x[i0] + a * x[i0 + 1]).astype(np.float32)


def render(head, line):
    ch, bins, up, dw, dwb, w, wb = head
    T, hop, sr, feats, f0e, ph, _ = line
    h2 = hop // up; L = (T - 1) * hop
    x = up_frames(feats, up)                                                   # [T2, ch]
    if up > 1:                                                                 # depthwise 3-tap, zero padding
        xp = np.pad(x, ((1, 1), (0, 0)))
        x = (xp[:-2] * dw[:, 0] + xp[1:-1] * dw[:, 1] + xp[2:] * dw[:, 2] + dwb).astype(np.float32)
    hd = (x @ w.T + wb).astype(np.float32)                                     # [T2, 4 bins]
    logmag, cs, sn, gate = (hd[:, k * bins:(k + 1) * bins] for k in range(4))
    # harmonic source, in float64 as model.harmonic_source: per-sample F0 / voicing, linear between frame centres
    f0u = up_frames(f0e.T.astype(np.float64), up).astype(np.float64)          # (torch: f0e.float() then upsample)
    f0u = up_frames(f0e.T, up).astype(np.float64)
    n = (f0u.shape[0] - 1) * h2 + 1
    t = np.arange(n) * ((f0u.shape[0] - 1) / (n - 1))
    i0 = np.minimum(t.astype(np.int64), f0u.shape[0] - 2); a = t - i0
    lerp = lambda v: (1 - a) * v[i0] + a * v[i0 + 1]
    f0 = lerp(np.maximum(np.exp(f0u[:, 0]), 50.0))
    v = lerp(1 / (1 + np.exp(-f0u[:, 1])))
    phi = np.remainder(2 * np.pi * np.cumsum(f0 / sr), 2 * np.pi)
    K = np.maximum(np.floor(0.95 * sr / 2 / f0), 1)
    den = np.sin(phi / 2); ok = np.abs(den) > 1e-6
    e = np.where(ok, np.sin(K * phi / 2) * np.sin((K + 1) * phi / 2) / np.where(ok, den, 1.0), 0.0)
    e = (e * v).astype(np.float32)[:L]
    win = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(NFFT) / NFFT)).astype(np.float32)   # periodic hann
    ep = np.pad(e, NFFT // 2, mode='reflect')
    T2 = hd.shape[0]
    S = np.stack([np.fft.rfft(ep[t * h2:t * h2 + NFFT] * win) for t in range(T2)]).astype(np.complex64)
    mag = np.abs(S); c = mag / (mag + 1)
    hh = np.clip((1 - 1 / (1 + np.exp(-gate))) * c, 1e-4, 1 - 1e-4)
    nrm = np.maximum(np.sqrt(cs ** 2 + sn ** 2), 1e-6); r = (cs + 1j * sn) / nrm
    u = np.cos(ph) + 1j * np.sin(ph)
    spec = np.exp(np.minimum(logmag, 8)) * (np.sqrt(hh) * r * S / np.maximum(mag, 1e-6) + np.sqrt(1 - hh) * u)
    # istft: irfft, window, overlap-add, divide by the summed squared window, drop the centre padding
    out = np.zeros((T2 - 1) * h2 + NFFT, np.float64); env = np.zeros_like(out)
    for t in range(T2):
        out[t * h2:t * h2 + NFFT] += np.fft.irfft(spec[t], NFFT) * win
        env[t * h2:t * h2 + NFFT] += win.astype(np.float64) ** 2
    y = out / np.where(env > 1e-11, env, 1.0)
    return y[NFFT // 2:NFFT // 2 + L].astype(np.float32), hd


def snr(ref, y):
    return 10 * np.log10(np.sum(ref.astype(np.float64) ** 2) / max(np.sum((ref.astype(np.float64) - y) ** 2), 1e-20))


def main():
    d = Path(sys.argv[1]); head = read_head(d / 'HEADW.BIN')
    dev = Path(sys.argv[2]) if len(sys.argv) > 2 else None
    for i in range(10):
        p = d / f'LINE{i}.BIN'
        if not p.exists():
            break
        line = read_line(p, head[0], head[1], head[2])
        y, hd = render(head, line)
        ref = line[6].astype(np.float32) / 32767
        msg = f'LINE{i}: numpy vs torch SNR {snr(ref, y):5.1f} dB'
        if i == 0 and (d / 'PROJ0.BIN').exists():
            pj = np.frombuffer((d / 'PROJ0.BIN').read_bytes(), '<f4').reshape(-1, hd.shape[0]).T
            msg += f' | projection max err {np.abs(pj - hd).max():.2e}'
        if dev is not None and (dev / f'OUT{i}.RAW').exists():
            yd = np.frombuffer((dev / f'OUT{i}.RAW').read_bytes(), '<i2').astype(np.float32) / 32767
            msg += f' | device vs torch {snr(ref, yd[:len(ref)]):5.1f} dB, device vs numpy {snr(y, yd[:len(y)]):5.1f} dB'
        print(msg)


if __name__ == '__main__':
    main()
