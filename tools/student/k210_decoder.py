"""The dense HN decoder (DenseDecoderNet) on the K210 KPU with our own compiler (tools/k210/kpu.py).

    python -m tools.student.k210_decoder CKPT [--bundle OUT.bin] [--wav-dir DIR]

Each RepVGG block reads the 3 F0 / energy side channels next to its 384 main ones; the KPU only runs plain chains, so
the side values ride through the chain as 6 pass-through channels, leaky(s) and leaky(-s): leaky(s) - leaky(-s) =
1.1 s exactly (slope 0.1), so the next layer reads s with +-1/1.1 weights. Zero padding stays exact (both copies 0 where
s is). Layer 0 (the 1x1 input projection, no activation) emits s and -s (read back with +-1/2). The last block emits only
the 384 features. So: 7 plain layers, 195 -> 390 (1x1), 5 x 390 -> 390 (3-tap, leaky), 390 -> 384 (3-tap, leaky).

As k210_f0net: input channels rescaled on the CPU side (x * in_scale), output channels get their own scale undone on
the CPU (feature = y / out_scale), cross-layer equalization, bias correction, time folded into rows of W frames with a
halo of one frame per 3-tap layer. Calibrates on presets_train lines (teacher durations and F0, as the decoder trained),
reports int8 KPU simulation vs float on presets_eval lines: decoder features, and the audio after the float head.
"""
import argparse
import copy
import json
from pathlib import Path

import numpy as np
import torch

from tools.k210 import kpu
from tools.paths import DATA, fix
from tools.student.data import load_item
from tools.student.k210_f0net import load as load_stage1
from tools.student.model import F0_OUT, DecoderNet, SpectralHead, deploy, make_decoder
from tools.student.train_decoder import Encoder, synth, teacher_f0e

LEAKY_GAIN = 1.1      # leaky(s) - leaky(-s), slope 0.1


@torch.no_grad()
def repdw_float_layers(dec):
    """Deployed RepDW DecoderNet -> kpu.FloatLayers: 1x1 input projection, then per block the depthwise 3-tap and the
    pointwise 1x1, both leaky (a plain chain already: no side input)."""
    dec = deploy(copy.deepcopy(dec))
    fls = [kpu.FloatLayer(dec.inp.weight.double().numpy()[..., None], dec.inp.bias.double().numpy())]
    for blk in list(dec.a) + list(dec.b):
        dw, pw = blk.deployed
        fls.append(kpu.FloatLayer(kpu.time_kernel(dw.weight.double().numpy()), dw.bias.double().numpy(), True, 'leaky'))
        fls.append(kpu.FloatLayer(pw.weight.double().numpy()[..., None], pw.bias.double().numpy(), False, 'leaky'))
    return fls


def float_layers(dec):
    return repdw_float_layers(dec) if isinstance(dec, DecoderNet) else dense_float_layers(dec)


@torch.no_grad()
def dense_float_layers(dec):
    """Deployed DenseDecoderNet -> kpu.FloatLayers on [aligned 192 + f0e 3] inputs, side channels passed through."""
    dec = copy.deepcopy(dec).eval()
    for blk in dec.blocks:
        blk.reparameterize()
    ch, S = dec.inp.out_channels, F0_OUT
    wi, bi = dec.inp.weight[:, :, 0].double().numpy(), dec.inp.bias.double().numpy()
    cin = wi.shape[1]
    w0 = np.zeros((ch + 2 * S, cin, 1, 1)); b0 = np.zeros(ch + 2 * S)
    w0[:ch, :, 0, 0], b0[:ch] = wi, bi
    for k in range(S):                                   # s and -s (no activation on layer 0)
        w0[ch + k, cin - S + k] = 1.0
        w0[ch + S + k, cin - S + k] = -1.0
    fls = [kpu.FloatLayer(w0, b0)]
    gain = 2.0                                           # p - n = gain * s for the layer being read
    for i, blk in enumerate(dec.blocks):
        conv = blk.deployed
        w, b = conv.weight.double().numpy(), conv.bias.double().numpy()   # [ch, ch + S, 3]
        last = i == len(dec.blocks) - 1
        oc = ch if last else ch + 2 * S
        w1 = np.zeros((oc, ch + 2 * S, 3)); b1 = np.zeros(oc)
        w1[:ch, :ch], b1[:ch] = w[:, :ch], b
        w1[:ch, ch:ch + S] = w[:, ch:] / gain            # s = (p - n) / gain
        w1[:ch, ch + S:] = -w[:, ch:] / gain
        if not last:
            for k in range(S):                           # pre-activation s and -s at the centre tap -> leaky
                w1[ch + k, ch + k, 1], w1[ch + k, ch + S + k, 1] = 1 / gain, -1 / gain
                w1[ch + S + k, ch + k, 1], w1[ch + S + k, ch + S + k, 1] = -1 / gain, 1 / gain
        fls.append(kpu.FloatLayer(kpu.time_kernel(w1), b1, False, 'leaky'))
        gain = LEAKY_GAIN
    return fls


def run_float(fls, x):
    for fl in fls:
        x = kpu.float_layer(fl, x)[1]
    return x


def equalize(fls, calib_maps, ch):
    """Per-channel input scales folded into layer 0, per-channel output scales into the last layer."""
    x = np.concatenate([m.reshape(m.shape[0], -1) for m in calib_maps], 1)
    in_scale = 1.0 / np.maximum(np.abs(x).max(1), 1e-3)
    y = np.concatenate([run_float(fls, m).reshape(ch, -1) for m in calib_maps], 1)
    out_scale = 1.0 / np.maximum(np.percentile(np.abs(y), 99.99, axis=1), 1e-3)
    fls = copy.deepcopy(fls)
    fls[0].w = fls[0].w / in_scale[None, :, None, None]
    fls[-1].w = fls[-1].w * out_scale[:, None, None, None]
    fls[-1].b = fls[-1].b * out_scale
    return fls, in_scale, out_scale


def compile_decoder(dec, cfg, fls, maps, n_calib, ch, width, pct=100.0, cle=1.0, h_min=0):
    """Equalize, compile and range the KPU chain from folded input maps (the first n_calib calibrate). QAT nets use
    the ranges they trained against and no cross-layer equalization. -> (chain, fq, in_scale, out_scale, H)."""
    fq, in_scale, out_scale = equalize(fls, maps[:n_calib], ch)
    calib = [m * in_scale[:, None, None] for m in maps[:n_calib]]
    if cle is not None and not cfg.get('qat'):           # rescaling channels would void the QAT ranges
        fq = kpu.equalize_chain(fq, calib, cle)
    H = max([m.shape[1] for m in maps] + [h_min])  # h_min: rows for the longest line it runs
    post = None
    if cfg.get('qat'):                                    # the ranges the QAT run trained against (not the last layer:
        post = [(float(dec.fq_inp.lo), float(dec.fq_inp.hi))]  # its channels carry export-time output scales)
        for blk in list(dec.a) + list(dec.b):
            post += [(float(f.lo), float(f.hi)) for f in blk.fq]
        post[-1] = None
    chain = kpu.compile_chain(fq, calib, H, width, pct, post_ranges=post)
    return chain, fq, in_scale, out_scale, H


def snr(ref, got):
    return 10 * np.log10(np.sum(ref.astype(np.float64) ** 2) / max(np.sum((ref.astype(np.float64) - got) ** 2), 1e-20))


@torch.no_grad()
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('ckpt')
    ap.add_argument('--calib', type=int, default=12, help='calibration lines (presets_train)')
    ap.add_argument('--test', type=int, default=6, help='held-out lines (presets_eval)')
    ap.add_argument('--width', type=int, default=64, help='frames per folded row (incl. 2 x halo)')
    ap.add_argument('--pct', type=float, default=100.0, help='activation range percentile (100 = min/max)')
    ap.add_argument('--cle', type=float, default=1.0, help='cross-layer equalization alpha (omit: none)')
    ap.add_argument('--bundle', help='write a glados-k210 kpunet board test bundle (the chain + 2 test lines with golden outputs)')
    ap.add_argument('--layers', action='store_true', help='per-layer int8 vs float SNR on the first test line')
    ap.add_argument('--wav-dir', help='write teacher / float / int8 renders of the test lines here')
    args = ap.parse_args()
    ck = torch.load(Path(args.ckpt).expanduser(), map_location='cpu', weights_only=False)
    cfg = ck['config']; sr, hop = cfg['sr'], cfg['hop']
    assert not cfg.get('dec_norm'), 'no --dec-norm (the KPU cannot take line statistics)'
    stats = type('S', (), dict(e_mean=ck['stats']['e_mean'], e_std=ck['stats']['e_std']))
    _, phon, _, sproj = load_stage1(cfg['stage1'])
    enc = Encoder(phon.eval(), sproj.eval(), 'cpu')
    dec = make_decoder(cfg).eval(); dec.load_state_dict(ck['dec'])
    head = SpectralHead(ch=cfg['ch'], hn_sr=sr, up=cfg.get('head_up', 1)).eval(); head.load_state_dict(ck['head'])
    ch = cfg['ch']
    work = Path(fix(cfg['work'])); render = work / 'render'
    rows = lambda m: [json.loads(l)['utt'] for l in open(DATA / f'corpus_work/manifests/{m}.jsonl')]
    pick = lambda us, n: us[::max(1, len(us) // n)][:n]          # evenly spaced through the manifest
    utts = pick(rows('presets_train'), args.calib) + pick(rows('presets_eval'), args.test)
    fls = float_layers(dec)
    halo = len(dec.blocks) if hasattr(dec, 'blocks') else len(dec.a) + len(dec.b)      # 3-tap layers
    xs, refs, f0es, items = [], [], [], []
    for u in utts:
        it = load_item(render / 'feat' / f'{u}.npz', sr, hop)
        f0e = teacher_f0e(it, stats, cfg.get('f0_refined'))[None]
        aligned = enc([it])[0][None]
        xs.append(torch.cat([aligned, f0e], 1)[0].double().numpy())
        refs.append(dec(aligned, f0e)[0].double().numpy())
        f0es.append(f0e); items.append(it)
    # 1. the pass-through chain in float, on the whole line as one row, against PyTorch
    x0 = xs[-1]
    y0 = run_float(fls, x0[:, None, :])[:, 0, :]
    print(f'float chain vs PyTorch decoder: max |err| {np.abs(y0 - refs[-1]).max():.2e} (features rms {np.sqrt((refs[-1] ** 2).mean()):.3f})'
          + (' [QAT: PyTorch runs fake-quantized, the float chain does not]' if cfg.get('qat') else ''))
    # 2. calibrate, equalize, compile, simulate
    maps = [kpu.fold_time(x, args.width, halo) for x in xs]
    chain, fq, in_scale, out_scale, H = compile_decoder(dec, cfg, fls, maps, args.calib, ch, args.width, args.pct, args.cle)
    print(f'compiled: {len(chain.layers)} layers, blob {len(chain.blob) / 1e6:.2f} MB, map {H} x {args.width}')
    if args.bundle:
        cases = [(f'decoder {utts[j]} H{maps[j].shape[1]}', chain.iq.q(maps[j] * in_scale[:, None, None]))
                 for j in range(args.calib, min(args.calib + 2, len(utts)))]
        n = kpu.write_chain_bundle(args.bundle, chain, cases)
        print(f'bundle: {n} bytes ({len(cases)} cases) -> {args.bundle}')
    if args.layers:                                       # where the int8 error comes from: per-layer SNR vs float
        j = args.calib
        xf = maps[j] * in_scale[:, None, None]
        xf = np.pad(xf, ((0, 0), (0, H - xf.shape[1]), (0, 0)))
        xq = chain.iq.q(xf); qi = chain.iq
        for i, (fl, L) in enumerate(zip(fq, chain.layers)):
            pre, xf = kpu.float_layer(fl, xf)
            if cfg.get('qat'):                            # compare with the network as it trained (quantized between layers)
                xf = L.oq.dq(L.oq.q(xf))
            xq = kpu.simulate(L, xq)
            got = L.oq.dq(xq)
            main, side = slice(0, ch), slice(ch, None)
            r = np.abs(xf[main]).reshape(ch, -1).max(1)
            print(f'  layer {i}: int8 vs float SNR main {snr(xf[main], got[main]):5.1f} dB'
                  + (f', side {snr(xf[side], got[side]):5.1f} dB' if xf.shape[0] > ch else '')
                  + f' | output range {255 / L.oq.scale:6.2f}, per-channel max: median {np.median(r):.2f}, max {r.max():.2f}')
    if cfg.get('qat'):                                    # the export's quantized float chain vs PyTorch's fake-quant net
        j = args.calib; T = xs[j].shape[1]
        xf = np.pad(maps[j] * in_scale[:, None, None], ((0, 0), (0, H - maps[j].shape[1]), (0, 0)))
        xf = chain.iq.dq(chain.iq.q(xf))
        for fl, L in zip(fq, chain.layers):
            xf = L.oq.dq(L.oq.q(kpu.float_layer(fl, xf)[1]))
        g = kpu.unfold_time(xf, T, halo) / out_scale[:, None]
        print(f'  quantized float chain vs PyTorch QAT decoder: features SNR {snr(refs[j][:, :-halo - 2], g[:, :-halo - 2]):.1f} dB')
    feat_snr, aud_snr, mel_f, mel_q = [], [], [], []
    from tools.student import packed
    from tools.student.disc import MelLoss
    melloss = MelLoss(sr)
    mel_to_teacher = lambda y, t: float(melloss(torch.as_tensor(y, dtype=torch.float32)[None], torch.as_tensor(t, dtype=torch.float32)[None]))
    wav = Path(args.wav_dir) if args.wav_dir else None
    if wav:
        wav.mkdir(parents=True, exist_ok=True)
    for j in range(args.calib, len(utts)):
        T = xs[j].shape[1]
        xq = chain.iq.q(maps[j] * in_scale[:, None, None])
        xq = np.pad(xq, ((0, 0), (0, H - xq.shape[1]), (0, 0)), constant_values=chain.iq.q(np.zeros(1))[0])
        y = chain.zq.dq(chain.run(xq))
        got = kpu.unfold_time(y, T, halo) / out_scale[:, None]
        e = halo + 2                                       # the last `halo` frames see the folded map's non-zero tail
        feat_snr.append(snr(refs[j][:, :-e], got[:, :-e]))
        L = (T - 1) * hop
        ya = synth(lambda *_: torch.as_tensor(refs[j], dtype=torch.float32)[None], head, None, f0es[j], hop, L)[0].numpy()
        yb = synth(lambda *_: torch.as_tensor(got, dtype=torch.float32)[None], head, None, f0es[j], hop, L)[0].numpy()
        aud_snr.append(snr(ya[:-e * hop], yb[:-e * hop]))
        _, tw = packed.read_wav(render / 'wav' / f'{utts[j]}.wav')
        tw = tw.astype(np.float32)[:L] / 32768.0
        mel_f.append(mel_to_teacher(ya[:len(tw)], tw)); mel_q.append(mel_to_teacher(yb[:len(tw)], tw))
        if wav:
            from scipy.io import wavfile
            for tag, a in (('float', ya), ('int8', yb)):
                wavfile.write(wav / f'{utts[j]}_{tag}.wav', sr, (np.clip(a, -1, 1) * 32767).astype(np.int16))
        print(f'  {utts[j]}: features SNR {feat_snr[-1]:5.1f} dB, audio (int8 vs PyTorch decoder, same head) {aud_snr[-1]:5.1f} dB'
              f' | mel L1 to teacher: PyTorch {mel_f[-1]:.3f}, int8 {mel_q[-1]:.3f}')
    print(f'int8 KPU decoder: features {np.mean(feat_snr):.1f} dB, audio {np.mean(aud_snr):.1f} dB vs PyTorch; '
          f'mel L1 to teacher PyTorch {np.mean(mel_f):.3f}, int8 {np.mean(mel_q):.3f} (mean of {len(feat_snr)} held-out lines)')


if __name__ == '__main__':
    main()
