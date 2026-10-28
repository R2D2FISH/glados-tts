"""Spectral head test vectors for the K210 (glados-k210/headrun): the head weights of a decoder checkpoint and, per
line, the PyTorch decoder features, F0 input, noise phases and reference audio, so the device can reproduce
synth()'s head + HN glue + iSTFT sample for sample.

    python -m tools.k210.head_export CKPT OUT_DIR UTT [UTT ...]
    python -m tools.k210.sdsync push OUT_DIR /HEAD

All little-endian. HEADW.BIN: u32 magic 'HEAD', ch, bins, up, then f32 up_dw weight [ch, 3] + bias [ch] (when up > 1),
proj weight [4 bins, ch] + bias [4 bins]. LINEn.BIN: u32 magic 'LINE', T (decoder frames), hop (decoder), sr, then f32
feats [T, ch] (decoder output), f0e [3, T], noise phases [T2, bins] (T2 = up (T - 1) + 1, hn_glue's torch.rand
draw), int16 reference [(T - 1) hop]. PROJ0.BIN: f32 head output [4 bins, T2] of line 0 (the projection on its own).
"""
import struct
import sys
from pathlib import Path

import numpy as np
import torch

from tools.paths import fix
from tools.student.data import load_item
from tools.student.k210_f0net import load as load_stage1
from tools.student.model import N_BINS, SpectralHead, make_decoder, upsample_frames
from tools.student.train_decoder import Encoder, synth, teacher_f0e


def main():
    ck = torch.load(Path(sys.argv[1]).expanduser(), map_location='cpu', weights_only=False)
    out = Path(sys.argv[2]); out.mkdir(parents=True, exist_ok=True)
    cfg = ck['config']; sr, hop, up = cfg['sr'], cfg['hop'], cfg.get('head_up', 1)
    assert cfg.get('hn') and not cfg.get('micro') and not cfg.get('micro_gan'), 'HN head without microprosody only'
    stats = type('S', (), dict(e_mean=ck['stats']['e_mean'], e_std=ck['stats']['e_std']))
    _, phon, _, sproj = load_stage1(cfg['stage1'])
    enc = Encoder(phon.eval(), sproj.eval(), 'cpu')
    dec = make_decoder(cfg).eval(); dec.load_state_dict(ck['dec'])
    head = SpectralHead(ch=cfg['ch'], hn_sr=sr, up=up).eval(); head.load_state_dict(ck['head'])
    f32 = lambda t: t.detach().float().contiguous().numpy().astype('<f4').tobytes()
    with open(out / 'HEADW.BIN', 'wb') as f:
        f.write(struct.pack('<4I', 0x44414548, cfg['ch'], N_BINS, up))
        if up > 1:
            f.write(f32(head.up_dw.weight[:, 0, :])); f.write(f32(head.up_dw.bias))
        f.write(f32(head.proj.weight[:, :, 0])); f.write(f32(head.proj.bias))
    render = Path(fix(cfg['work'])) / 'render'
    with torch.no_grad():
        for i, u in enumerate(sys.argv[3:]):
            it = load_item(render / 'feat' / f'{u}.npz', sr, hop)
            T = int(it.frames.sum()); L = (T - 1) * hop; T2 = up * (T - 1) + 1
            f0e = teacher_f0e(it, stats, cfg.get('f0_refined'))[None]
            feats = dec(enc([it])[0][None], f0e, torch.from_numpy(it.style)[None])
            ph = torch.rand(1, N_BINS, T2, generator=torch.Generator('cpu').manual_seed(0)) * (2 * np.pi)   # hn_glue's draw
            y = synth(lambda *_: feats, head, None, f0e, hop, L)[0]                                         # same seed inside
            with open(out / f'LINE{i}.BIN', 'wb') as f:
                f.write(struct.pack('<4I', 0x454E494C, T, hop, sr))
                f.write(f32(feats[0].T)); f.write(f32(f0e[0])); f.write(f32(ph[0].T))
                f.write((y.clamp(-1, 1) * 32767).round().short().numpy().astype('<i2').tobytes())
            if i == 0:
                h = head(feats)
                (out / 'PROJ0.BIN').write_bytes(f32(h[0]))
            print(f'LINE{i}.BIN  {u}: T {T}, T2 {T2}, {L} samples ({L / sr:.2f} s), rms {y.pow(2).mean().sqrt():.4f}')
    print(f'HEADW.BIN: ch {cfg["ch"]}, bins {N_BINS}, up {up} -> {out}')


if __name__ == '__main__':
    main()
