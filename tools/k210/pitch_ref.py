"""Reference for the K210 pitch path (glados-k210 ttsrun), in plain numpy f32 and the device's order of operations:
decoder_f0e (F0Net's raw contour -> the decoder's F0 input) and TuneGRU frame by frame (f32, its PhonemeNet inputs
dequantized from the decoder input map's u8 codes, as the device reads them). Port these, not model.py / tune_net.py.
TUNEG.BIN is TuneGRU's device file (write_tune).

    python -m tools.k210.pitch_ref         # checks both against PyTorch on presets_eval lines
"""
import math
import struct
from pathlib import Path

import numpy as np

from tools.student.tune_net import A440, CENTS, MAX_CORR

HANN7 = (lambda w: (w / w.sum()).astype(np.float32))(
    (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(9) / 8)).astype(np.float32)[1:-1])   # torch.hann_window(9, periodic=False)[1:-1]


def decoder_f0e(raw, cents=0.0, vthr=0.0):
    """[3, T] F0Net output -> [3, T] decoder F0 input (model.decoder_f0e + smooth_f0)."""
    raw = raw.astype(np.float32); T = raw.shape[1]
    v = raw[1] > vthr
    t = np.arange(T)
    lf = (np.interp(t, t[v], raw[0][v]) if v.any() else raw[0]).astype(np.float32) + np.float32(cents * np.log(2) / 1200)
    lp = np.pad(lf, 3, mode='edge')
    lf0 = sum(HANN7[k] * lp[k:k + T] for k in range(7)).astype(np.float32)
    p = (1 / (1 + np.exp(-np.where(v, 4.0, -4.0)))).astype(np.float32)                 # sigmoid of the hard +-4 logit
    pp = np.pad(p, 2, mode='edge')
    pm = (sum(pp[k:k + T] for k in range(5)) / np.float32(5)).astype(np.float32)
    pm = np.clip(pm, 1e-4, 1 - 1e-4)
    return np.stack([lf0, np.log(pm / (1 - pm)).astype(np.float32), raw[2]]).astype(np.float32)


def quantize_rows(w):
    """int8 weights, one scale per output channel (row): w ~ q * s."""
    s = (np.maximum(np.abs(w.reshape(w.shape[0], -1)).max(1), 1e-12) / 127).astype(np.float32)
    q = np.clip(np.round(w / s.reshape(-1, *[1] * (w.ndim - 1))), -127, 127).astype(np.int8)
    return q, s


def feats(f0e):
    """TuneNet.feats: [3, T] f0e -> [6, T] (cents vs A440, its phase within the semitone, voicing, energy, slope)."""
    v = (f0e[1] > 0).astype(np.float32)
    c = ((f0e[0] - np.float32(A440)) * np.float32(CENTS) * v).astype(np.float32)
    ph = np.float32(2 * math.pi) * c / np.float32(100)
    d = np.clip(np.pad(c[1:] - c[:-1], (1, 0)), -200, 200) / np.float32(100)
    return np.stack([c / np.float32(1200), np.sin(ph), np.cos(ph), v, f0e[2], d]).astype(np.float32)


class TuneGRURef:
    """TuneGRU (tune_net.py, phon inputs) in f32, frame by frame like the device: input projection over [PhonemeNet
    features, feats], LayerNorm, GRU (PyTorch gate order r, z, n), output `look` frames late. The PhonemeNet features
    are u8 codes, (code - zp) * dq[c] (the decoder input map's quantization)."""

    def __init__(self, sd, look, dq, zp):
        g = lambda k: np.asarray(sd[k].detach().float().numpy() if hasattr(sd[k], 'detach') else sd[k], np.float32)
        self.look, self.dq, self.zp = int(look), np.asarray(dq, np.float32), np.float32(zp)
        self.w_in, self.b_in = g('inp.weight').reshape(len(g('inp.bias')), -1), g('inp.bias')
        self.ln_w, self.ln_b = g('norm.weight'), g('norm.bias')
        self.w_ih, self.b_ih = g('gru.weight_ih_l0'), g('gru.bias_ih_l0')
        self.w_hh, self.b_hh = g('gru.weight_hh_l0'), g('gru.bias_hh_l0')
        self.w_out, self.b_out = g('out.weight').reshape(-1), g('out.bias').reshape(-1)
        assert self.w_in.shape[1] == len(self.dq) + 6

    def correction(self, codes, f0e):
        """[P, T] codes, [3, T] f0e -> [T] cents (bounded +-MAX_CORR)."""
        T, ch, f32 = f0e.shape[1], len(self.b_in), np.float32
        u = (codes.astype(f32) - self.zp) * self.dq[:, None]
        x = np.pad(self.w_in @ np.concatenate([u, feats(f0e)]) + self.b_in[:, None], ((0, 0), (0, self.look)))
        mu = x.mean(0, dtype=f32); var = ((x - mu) ** 2).mean(0, dtype=f32)
        n = ((x - mu) / np.sqrt(var + f32(1e-5)) * self.ln_w[:, None] + self.ln_b[:, None]).astype(f32)
        gi = (self.w_ih @ n + self.b_ih[:, None]).astype(f32)
        sig = lambda a: (f32(1) / (f32(1) + np.exp(-a))).astype(f32)
        h, y = np.zeros(ch, f32), np.zeros(T, f32)
        for j in range(T + self.look):
            gh = self.w_hh @ h + self.b_hh
            r, z = sig(gi[:ch, j] + gh[:ch]), sig(gi[ch:2 * ch, j] + gh[ch:2 * ch])
            nn = np.tanh(gi[2 * ch:, j] + r * gh[2 * ch:])
            h = ((f32(1) - z) * nn + z * h).astype(f32)
            if j >= self.look:
                y[j - self.look] = self.w_out @ h + self.b_out[0]
        return (np.float32(MAX_CORR) * np.tanh(y / np.float32(MAX_CORR) * 10)).astype(np.float32)

    def tune(self, codes, f0e):
        out = f0e.copy()
        corr = self.correction(codes, f0e) / np.float32(CENTS)
        out[0] = np.where(f0e[1] > 0, f0e[0] + corr, f0e[0])
        return out


_TUNG = 0x474E5554
_PARTS = ('dq', 'w_in', 'b_in', 'ln_w', 'ln_b', 'w_ih', 'b_ih', 'w_hh', 'b_hh', 'w_out', 'b_out')


def write_tune(path, ref: TuneGRURef):
    """TUNEG.BIN: 'TUNG', ch, look, n_phon, f32 MAX_CORR, A440, CENTS, zp, then f32 dq [n_phon], w_in [ch, n_phon + 6],
    b_in [ch], ln_w [ch], ln_b [ch], w_ih [3 ch, ch], b_ih [3 ch], w_hh [3 ch, ch], b_hh [3 ch], w_out [ch], b_out [1]."""
    b = struct.pack('<4I4f', _TUNG, len(ref.b_in), ref.look, len(ref.dq), MAX_CORR, A440, CENTS, ref.zp)
    b += b''.join(getattr(ref, k).astype('<f4').tobytes() for k in _PARTS)
    with open(path, 'wb') as f:
        f.write(b)
    return len(b)


def read_tune(path):
    """TUNEG.BIN -> TuneGRURef."""
    b = open(path, 'rb').read()
    magic, ch, look, P = struct.unpack('<4I', b[:16]); zp = struct.unpack('<f', b[28:32])[0]
    assert magic == _TUNG
    sizes = dict(dq=P, w_in=ch * (P + 6), b_in=ch, ln_w=ch, ln_b=ch, w_ih=3 * ch * ch, b_ih=3 * ch, w_hh=3 * ch * ch, b_hh=3 * ch, w_out=ch, b_out=1)
    o, v = 32, {}
    for k in _PARTS:
        v[k] = np.frombuffer(b, '<f4', sizes[k], o).copy(); o += 4 * sizes[k]
    assert o == len(b)
    sd = {'inp.weight': v['w_in'].reshape(ch, P + 6), 'inp.bias': v['b_in'], 'norm.weight': v['ln_w'], 'norm.bias': v['ln_b'],
          'gru.weight_ih_l0': v['w_ih'].reshape(3 * ch, ch), 'gru.bias_ih_l0': v['b_ih'], 'gru.weight_hh_l0': v['w_hh'].reshape(3 * ch, ch),
          'gru.bias_hh_l0': v['b_hh'], 'out.weight': v['w_out'], 'out.bias': v['b_out']}
    return TuneGRURef(sd, look, v['dq'], zp)


def load_gru(path):
    """TuneGRU checkpoint (tune_net.py --arch gru --phon) -> (state dict, config)."""
    import torch
    ck = torch.load(Path(path).expanduser(), map_location='cpu', weights_only=False)
    assert ck['config'].get('arch') == 'gru' and ck['config'].get('phon'), 'TuneGRU with PhonemeNet inputs'
    return ck['model'], ck['config']


def main():
    import json, torch
    from tools.paths import DATA
    from tools.student import tune_net as tn
    from tools.student.model import decoder_f0e as dec_f0e_torch
    sd, cfg = load_gru(DATA / 'student/tune_gru/best.pt')
    net = tn.TuneGRU(cfg['ch'], cfg['look'], 192); net.load_state_dict(sd); net.eval()
    ref = TuneGRURef(sd, cfg['look'], np.ones(192, np.float32), 0.0)        # float features passed as the "codes"
    phon = tn.phon_features(cfg['phon'], 'cpu')
    rd = lambda m: [json.loads(l)['utt'] for l in open(DATA / f'corpus_work/manifests/{m}.jsonl')]
    val = tn.load_split(rd('presets_eval')[:12], DATA / 'student/relabel_8x4/render/feat', DATA / 'student/f0_refined_relabel')
    e_f0e, e_tune = [], []
    for it in val:
        tok, f = it[0], it[1]
        raw = f.copy(); raw[1] = raw[1] + 0.3 * np.sin(np.arange(f.shape[1]) * 0.7)      # a soft voicing to threshold
        a = decoder_f0e(raw)
        b = dec_f0e_torch(torch.from_numpy(raw)[None])[0].numpy()
        e_f0e.append(np.abs(a - b).max())
        ph = phon([it], f.shape[1])
        with torch.no_grad():
            ct = net(None, torch.from_numpy(a)[None], ph)[0].numpy()
        e_tune.append(np.abs(ref.correction(ph[0].numpy(), a) - ct).max())
    print(f'decoder_f0e numpy vs torch: max |err| {max(e_f0e):.2e} over {len(val)} lines')
    print(f'TuneGRU numpy vs torch: max |err| {max(e_tune):.2e} cents')


if __name__ == '__main__':
    main()
