"""Decoder + head on the K210 (glados-k210/ttsrun): the KPU decoder chain, its output dequantization, the head weights
and test lines for /TTS on the SD card, plus host references (int8 KPU simulation + head_ref.py with the same noise).

    python -m tools.k210.tts_export CKPT OUT_DIR [--lines N]       # writes OUT_DIR/sd (push to /TTS) and OUT_DIR/ref
    python -m tools.k210.sdsync push OUT_DIR/sd /TTS
    python -m tools.k210.tts_export --compare OUT_DIR PULLED_DIR    # device OUTn.RAW vs the references

sd/DEC.KPN: kpunet KPN2 bundle without cases (the chain). sd/DECQ.BIN: 'DECQ', width, halo, c_in, c_out, f32 output
scale, u32 output zero point, f32 out_scale [c_out] (feature = (q - zp) / scale / out_scale[c]). sd/HEADW.BIN as
head_export.py. sd/LINEn.BIN: 'LIN2', T, hop, sr, H (folded rows), map bytes, f32 f0e [3, T], then the u8 input map
as the AI SRAM image (kpu.pack of chain.iq.q(fold_time(x) * in_scale)). Noise phases are not stored: both sides hash
(frame * 257 + bin) with lowbias32 (noise_phases). ref/REFn.RAW: int16 reference audio.
"""
import argparse
import json
import struct
from pathlib import Path

import numpy as np
import torch

from tools.k210 import kpu
from tools.k210.head_ref import render as head_render, snr
from tools.paths import DATA, fix
from tools.student.data import load_item
from tools.student.k210_decoder import compile_decoder, float_layers
from tools.student.k210_f0net import load as load_stage1
from tools.student.model import N_BINS, SpectralHead, make_decoder
from tools.student.train_decoder import Encoder, teacher_f0e

NOISE_SEED = 0x9E3779B9


def noise_phases(t2, bins=N_BINS):
    """[t2, bins] f32 phases in [0, 2 pi): lowbias32(t * bins + b + seed) >> 8, scaled. glados-k210 ttsrun does the same."""
    h = (np.arange(t2 * bins, dtype=np.uint64) + NOISE_SEED) & 0xFFFFFFFF
    m = np.uint64(0xFFFFFFFF)
    h ^= h >> np.uint64(16); h = (h * np.uint64(0x7FEB352D)) & m
    h ^= h >> np.uint64(15); h = (h * np.uint64(0x846CA68B)) & m
    h ^= h >> np.uint64(16)
    return ((h >> np.uint64(8)).astype(np.float32) * (np.float32(2 * np.pi) / np.float32(16777216))).reshape(t2, bins)


def head_tuple(head, cfg):
    """head_ref.read_head's tuple from the module."""
    f = lambda t: t.detach().double().numpy().astype(np.float32)
    up = cfg.get('head_up', 1)
    dw = f(head.up_dw.weight[:, 0, :]) if up > 1 else None
    dwb = f(head.up_dw.bias) if up > 1 else None
    return cfg['ch'], N_BINS, up, dw, dwb, f(head.proj.weight[:, :, 0]), f(head.proj.bias)


@torch.no_grad()
def export(args):
    ck = torch.load(Path(args.ckpt).expanduser(), map_location='cpu', weights_only=False)
    cfg = ck['config']; sr, hop, ch = cfg['sr'], cfg['hop'], cfg['ch']
    stats = type('S', (), dict(e_mean=ck['stats']['e_mean'], e_std=ck['stats']['e_std']))
    _, phon, _, sproj = load_stage1(cfg['stage1'])
    enc = Encoder(phon.eval(), sproj.eval(), 'cpu')
    dec = make_decoder(cfg).eval(); dec.load_state_dict(ck['dec'])
    head = SpectralHead(ch=ch, hn_sr=sr, up=cfg.get('head_up', 1)).eval(); head.load_state_dict(ck['head'])
    halo = len(dec.a) + len(dec.b)
    render = Path(fix(cfg['work'])) / 'render'
    rows = lambda m: [json.loads(l)['utt'] for l in open(DATA / f'corpus_work/manifests/{m}.jsonl')]
    pick = lambda us, n: us[::max(1, len(us) // n)][:n]
    utts = pick(rows('presets_train'), args.calib) + pick(rows('presets_eval'), args.lines)
    xs, f0es = [], []
    for u in utts:
        it = load_item(render / 'feat' / f'{u}.npz', sr, hop)
        f0e = teacher_f0e(it, stats, cfg.get('f0_refined'))[None]
        xs.append(torch.cat([enc([it])[0][None], f0e], 1)[0].double().numpy()); f0es.append(f0e[0].numpy().astype(np.float32))
    maps = [kpu.fold_time(x, args.width, halo) for x in xs]
    chain, fq, in_scale, out_scale, H = compile_decoder(dec, cfg, float_layers(dec), maps, args.calib, ch, args.width)
    out = Path(args.out); sd, ref = out / 'sd', out / 'ref'
    sd.mkdir(parents=True, exist_ok=True); ref.mkdir(parents=True, exist_ok=True)
    kpu.write_chain_bundle(str(sd / 'DEC.KPN'), chain, [])
    (sd / 'DECQ.BIN').write_bytes(struct.pack('<5IfI', 0x51434544, args.width, halo, chain.layers[0].c_in, ch,
                                              chain.zq.scale, chain.zq.zp) + out_scale.astype('<f4').tobytes())
    with open(sd / 'HEADW.BIN', 'wb') as f:
        up = cfg.get('head_up', 1)
        f.write(struct.pack('<4I', 0x44414548, ch, N_BINS, up))
        f32 = lambda t: t.detach().float().contiguous().numpy().astype('<f4').tobytes()
        if up > 1:
            f.write(f32(head.up_dw.weight[:, 0, :])); f.write(f32(head.up_dw.bias))
        f.write(f32(head.proj.weight[:, :, 0])); f.write(f32(head.proj.bias))
    hd = head_tuple(head, cfg)
    for i, j in enumerate(range(args.calib, len(utts))):
        T = xs[j].shape[1]; Hj = maps[j].shape[1]
        xq = chain.iq.q(maps[j] * in_scale[:, None, None])
        img = kpu.pack(xq)
        yq = chain.run(np.pad(xq, ((0, 0), (0, H - Hj), (0, 0)), constant_values=chain.iq.zp)[:, :, :])[:, :Hj]
        # dequantize exactly as the device: f32 (q - zp) * (1 / scale) * (1 / out_scale[c])
        inv_s = np.float32(1.0 / chain.zq.scale); inv_o = (1.0 / out_scale).astype(np.float32)
        feats = ((kpu.unfold_time(yq, T, halo).astype(np.float32) - np.float32(chain.zq.zp)) * inv_s) * inv_o[:, None]
        t2 = hd[2] * (T - 1) + 1
        y, _ = head_render(hd, (T, hop, sr, feats.T.copy(), f0es[j], noise_phases(t2), None))
        (ref / f'REF{i}.RAW').write_bytes((np.clip(y, -1, 1) * 32767).round().astype('<i2').tobytes())
        with open(sd / f'LINE{i}.BIN', 'wb') as f:
            f.write(struct.pack('<5I', 0x324E494C, T, hop, sr, Hj) + struct.pack('<I', len(img)))
            f.write(f0es[j].astype('<f4').tobytes()); f.write(img)
        (ref / f'LINE{i}.TXT').write_text(utts[j])
        print(f'LINE{i}.BIN  {utts[j]}: T {T}, H {Hj}, map {len(img)} B, {(T - 1) * hop / sr:.2f} s')
    print(f'DEC.KPN {(sd / "DEC.KPN").stat().st_size} B ({len(chain.layers)} layers, compiled H {H} x {args.width}), halo {halo}')


def compare(out_dir, dev_dir):
    ref = Path(out_dir) / 'ref'
    for i in range(32):
        r, d = ref / f'REF{i}.RAW', Path(dev_dir) / f'OUT{i}.RAW'
        if not r.exists():
            break
        a = np.frombuffer(r.read_bytes(), '<i2').astype(np.float64)
        if not d.exists():
            print(f'LINE{i}: no device output'); continue
        b = np.frombuffer(d.read_bytes(), '<i2').astype(np.float64)[:len(a)]
        print(f'LINE{i} ({(ref / f"LINE{i}.TXT").read_text()}): device vs reference SNR {snr(a, b):.1f} dB, '
              f'identical samples {np.mean(a == b) * 100:.1f}%')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('ckpt', nargs='?')
    ap.add_argument('out', nargs='?')
    ap.add_argument('--compare', nargs=2, metavar=('OUT_DIR', 'DEVICE_DIR'))
    ap.add_argument('--lines', type=int, default=3)
    ap.add_argument('--calib', type=int, default=6)
    ap.add_argument('--width', type=int, default=128)
    args = ap.parse_args()
    if args.compare:
        compare(*args.compare)
    else:
        export(args)


if __name__ == '__main__':
    main()
