"""Reference for PhonemeNet on the K210 (glados-k210 ttsrun phon.rs), in plain numpy f32 and the device's order of
operations: tokens + preset -> aligned features [192, L] and durations. Conv blocks with BatchNorm folded in, the
BiLSTM, the duration branch and the embedding take int8 weights (one scale per output row / token). The preset's
StyleProj output is constant per preset, so it is precomputed: the embedding offset s_phon [192] and the duration
blocks' FiLM, folded into their row scales and biases. PHONW.BIN is the device file (write_phon).

    python -m tools.k210.phon_ref        # int8 reference vs PyTorch float on presets_eval lines
"""
import struct

import numpy as np

from tools.k210.pitch_ref import quantize_rows

f32 = np.float32


def _fold_bn(conv_w, bn):
    """Conv1d (no bias) + eval BatchNorm -> (w [oc, ic, k], b [oc])."""
    g = lambda t: t.detach().double().numpy()
    s = g(bn.weight) / np.sqrt(g(bn.running_var) + bn.eps)
    return (g(conv_w) * s[:, None, None]).astype(f32), (g(bn.bias) - g(bn.running_mean) * s).astype(f32)


class PhonRef:
    """PhonemeNet (model.py) + StyleProj per preset, quantized as on the device."""

    def __init__(self, phon, sproj, centroids, presets):
        import torch
        g = lambda t: t.detach().float().numpy()
        self.emb_q, self.emb_s = quantize_rows(g(phon.emb.weight))               # [N_TOK, 192] i8, [N_TOK]
        self.enc = [(*quantize_rows(w), b) for w, b in (_fold_bn(blk.conv.weight, blk.bn) for blk in phon.enc)]
        L = phon.lstm
        self.lstm = []
        for sfx in ('', '_reverse'):
            wi, wh = g(getattr(L, f'weight_ih_l0{sfx}')), g(getattr(L, f'weight_hh_l0{sfx}'))
            b = (g(getattr(L, f'bias_ih_l0{sfx}')) + g(getattr(L, f'bias_hh_l0{sfx}'))).astype(f32)
            self.lstm.append((*quantize_rows(wi), *quantize_rows(wh), b))           # gates i, f, g, o
        self.dur_in = (*quantize_rows(g(phon.dur_in.weight)[:, :, 0]), g(phon.dur_in.bias))
        dur = [_fold_bn(blk.conv.weight, blk.bn) for blk in phon.dur]
        self.dur_q = [quantize_rows(w) for w, _ in dur]
        self.dur_b = [b for _, b in dur]
        self.dur_out = (g(phon.dur_out.weight).reshape(-1), float(g(phon.dur_out.bias)[0]))
        # per preset: s_phon, and the duration blocks' (scale, bias) with the FiLM folded in
        self.presets = {}
        with torch.no_grad():
            for c in presets:
                st = torch.as_tensor(centroids[c])[None]
                s_phon = g(sproj(st)[0][0])
                film = sproj.films(st).get('dur')
                sb = []
                for i, ((q, s), b) in enumerate(zip(self.dur_q, self.dur_b)):
                    ga, be = (g(film[i][0][0, :, 0]), g(film[i][1][0, :, 0])) if film else (np.ones_like(b), np.zeros_like(b))
                    sb.append(((s * ga).astype(f32), (b * ga + be).astype(f32)))
                self.presets[c] = (s_phon, sb)

    @staticmethod
    def conv3(x, q, s, b):
        """[ic, L] -> [oc, L]: k=3, zero padding; acc in f32 over int8 weights, then * row scale + bias."""
        L = x.shape[1]
        xp = np.pad(x, ((0, 0), (1, 1)))
        acc = sum(q[:, :, j].astype(f32) @ xp[:, j:j + L] for j in range(3))
        return (acc * s[:, None] + b[:, None]).astype(f32)

    def lstm_dir(self, x, d, reverse):
        qi, si, qh, sh, b = self.lstm[d]
        H = qh.shape[1]; L = x.shape[1]
        gi = ((qi.astype(f32) @ x) * si[:, None] + b[:, None]).astype(f32)      # [4H, L]
        wh = qh.astype(f32)
        h, c, out = np.zeros(H, f32), np.zeros(H, f32), np.zeros((H, L), f32)
        sig = lambda a: (f32(1) / (f32(1) + np.exp(-a))).astype(f32)
        for t in (range(L - 1, -1, -1) if reverse else range(L)):
            z = gi[:, t] + (wh @ h) * sh
            i, f, gg, o = sig(z[:H]), sig(z[H:2 * H]), np.tanh(z[2 * H:3 * H]), sig(z[3 * H:])
            c = (f * c + i * gg).astype(f32)
            h = (o * np.tanh(c)).astype(f32)
            out[:, t] = h
        return out

    def __call__(self, tokens, preset):
        """[L] tokens -> (features [192, L] f32, log durations [L] f32, durations [L] int: round(exp), at least 1)."""
        s_phon, sb = self.presets[preset]
        x = (self.emb_q[tokens].astype(f32) * self.emb_s[tokens, None] + s_phon).T.astype(f32)
        for q, s, b in self.enc:
            x = (x + np.maximum(self.conv3(x, q, s, b), 0)).astype(f32)
        x = (x + np.concatenate([self.lstm_dir(x, 0, False), self.lstm_dir(x, 1, True)])).astype(f32)
        q, s, b = self.dur_in
        d = ((q.astype(f32) @ x) * s[:, None] + b[:, None]).astype(f32)
        for (q, s0), (s, b) in zip(self.dur_q, sb):
            d = (d + np.maximum(self.conv3(d, q, s, b), 0)).astype(f32)
        w, b = self.dur_out
        log_dur = (w @ d + f32(b)).astype(f32)
        return x, log_dur, np.maximum(np.round(np.exp(log_dur)), 1).astype(np.int64)


def write_phon(path, ref: PhonRef):
    """PHONW.BIN: 'PHON', n_tok, dim, n_enc, lstm H, dur_dim, n_dur, n_presets, then f32 emb scale [n_tok], i8 emb [n_tok, dim]; per enc block
    f32 scale [dim], bias [dim], i8 w [dim, dim, 3]; per LSTM direction (forward, reverse) f32 scale_ih [4H], scale_hh
    [4H], bias [4H] (ih + hh), i8 w_ih [4H, dim], w_hh [4H, H]; dur_in f32 scale [dd], bias [dd], i8 w [dd, dim]; per dur
    block i8 w [dd, dd, 3]; f32 dur_out w [dd], b; per preset u32 cluster, f32 s_phon [dim], per dur block scale [dd],
    bias [dd]. i8 arrays are padded to 4 bytes."""
    i8 = lambda q: q.tobytes() + bytes(-q.size % 4)
    f = lambda a: np.asarray(a, '<f4').tobytes()
    dim = ref.emb_q.shape[1]; H = ref.lstm[0][2].shape[1]; dd = ref.dur_in[0].shape[0]
    b = struct.pack('<8I', 0x4E4F4850, ref.emb_q.shape[0], dim, len(ref.enc), H, dd, len(ref.dur_q), len(ref.presets))
    b += f(ref.emb_s) + i8(ref.emb_q)
    for q, s, bb in ref.enc:
        b += f(s) + f(bb) + i8(q)
    for qi, si, qh, sh, bb in ref.lstm:
        b += f(si) + f(sh) + f(bb) + i8(qi) + i8(qh)
    q, s, bb = ref.dur_in
    b += f(s) + f(bb) + i8(q)
    for q, _ in ref.dur_q:
        b += i8(q)
    b += f(ref.dur_out[0]) + f([ref.dur_out[1]])
    for c, (s_phon, sb) in sorted(ref.presets.items()):
        b += struct.pack('<I', c) + f(s_phon) + b''.join(f(s) + f(bb) for s, bb in sb)
    with open(path, 'wb') as fh:
        fh.write(b)
    return len(b)


def main():
    import json
    import torch
    from tools.paths import DATA
    from tools.student import data as sdata, packed
    from tools.student.k210_f0net import load
    from tools.student.preview import PRESETS
    _, phon, _, sproj = load('work/student/stage1_presets_pos/best.pt')
    ref = PhonRef(phon, sproj, sdata.CENTROIDS, sorted(PRESETS))
    rows = [json.loads(l) for l in open(DATA / 'corpus_work/manifests/presets_eval.jsonl')][::40][:40]
    feat = DATA / 'student/relabel_8x4/render/feat'
    snrs, flips, tot, dT, T0 = [], 0, 0, [], []
    for r in rows:
        p = feat / f"{r['utt']}.npz"
        if not packed.exists(p) or r['style'] not in PRESETS:
            continue
        tok = packed.load(p)['tokens'].astype(np.int64)
        st = torch.as_tensor(sdata.CENTROIDS[r['style']])[None]
        with torch.no_grad():
            s_phon, _ = sproj(st)
            xf, ld = phon(torch.as_tensor(tok)[None], torch.tensor([len(tok)]), s_phon, sproj.films(st).get('dur'))
        xf, df = xf[0].numpy(), torch.round(torch.exp(ld[0])).clamp(min=1).long().numpy()
        x, _, d = ref(tok, r['style'])
        snrs.append(10 * np.log10((xf ** 2).sum() / ((x - xf) ** 2).sum()))
        flips += int((d != df).sum()); tot += len(d)
        dT.append(int(d.sum() - df.sum())); T0.append(int(df.sum()))
    print(f'{len(snrs)} lines, {tot} tokens: features int8 vs float SNR {np.mean(snrs):.1f} dB (min {np.min(snrs):.1f}); '
          f'durations differing {flips} ({flips / tot * 100:.1f}%), line length change (teacher hops) {dT} of ~{int(np.mean(T0))}')


if __name__ == '__main__':
    main()
