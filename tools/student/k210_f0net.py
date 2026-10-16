"""F0Net on the K210 KPU with our own compiler (tools/k210/kpu.py), one weight set per tone preset.

    python -m tools.student.k210_f0net ~/hdd/machine-learning/tts/student/stage1_presets_pos/best.pt \
        [--bundle ../glados-k210/kpunet/net.bin --bundle-preset deadpan]

Per preset: RepDW blocks folded, the preset's FiLM folded into the convs, the constant style channels
folded into the input layer's bias. Input channels are rescaled on the CPU side (x * in_scale) and
output channels get their own affine (out = (y - out_shift) / out_scale), both compensated in the
weights, so every channel uses the full int8 range (log-F0 especially: one shared range with the
voicing logit would cost ~4x the resolution). Time is folded into rows of W frames with a halo of
one frame per 3-tap layer (kpu.fold_time). Calibrates on presets_train utterances (student durations,
as at runtime) and reports int8-KPU-simulation vs float PyTorch on presets_eval ones.
"""
import argparse
import copy
import json
from pathlib import Path

import numpy as np
import torch

from tools.k210 import kpu
from tools.student import data as sdata
from tools.student.data import student_frames, use_preset_centroids
from tools.student.model import (F0Net, PhonemeNet, POS_CH, STYLE_CH, StyleProj, deploy, position_channels, smooth_f0)
from tools.student.preview import PRESETS

ENC = 192


def load(ckpt):
    ck = torch.load(Path(ckpt).expanduser(), map_location='cpu', weights_only=False)
    cfg = ck['config']
    use_preset_centroids(cfg['preset_centroids'])
    phon = PhonemeNet(noise_dim=cfg.get('noise', 0))
    f0net = F0Net(block=cfg['block'], style_ch=STYLE_CH, pos_ch=POS_CH if cfg.get('pos') else 0)
    film = dict(film_f0=(len(f0net.blocks), f0net.inp.out_channels), film_dur=(len(phon.dur), phon.dur_in.out_channels)) if cfg.get('film') else {}
    sproj = StyleProj(**film)
    phon.load_state_dict(ck['phoneme']); f0net.load_state_dict(ck['f0']); sproj.load_state_dict(ck['style_proj'])
    for m in (phon, f0net, sproj):
        m.eval()
    return cfg, phon, f0net, sproj


@torch.no_grad()
def preset_f0net(f0net, sproj, cluster):
    """Deployed F0Net with this preset's FiLM folded in; returns (net, style frame vector [16])."""
    st = torch.as_tensor(sdata.CENTROIDS[cluster])[None]
    net = deploy(copy.deepcopy(f0net))
    films = sproj.films(st).get('f0')
    if films:
        net.fold_film(films)
    return net, sproj(st)[1][0]


@torch.no_grad()
def float_layers(net, s_frame):
    """Deployed, FiLM-folded F0Net -> kpu.FloatLayers on [enc 192 + pos] inputs (style folded)."""
    w = net.inp.weight[:, :, 0].double()
    b = net.inp.bias.double() + w[:, ENC:ENC + STYLE_CH] @ s_frame.double()
    keep = list(range(ENC)) + list(range(ENC + STYLE_CH, w.shape[1]))
    fls = [kpu.FloatLayer(w[:, keep, None, None].numpy(), b.numpy())]
    for blk in net.blocks:
        dw, pw = blk.deployed
        fls.append(kpu.FloatLayer(kpu.time_kernel(dw.weight.double().numpy()), dw.bias.double().numpy(), True, 'leaky'))
        fls.append(kpu.FloatLayer(pw.weight.double().numpy()[..., None], pw.bias.double().numpy(), False, 'leaky'))
    fls.append(kpu.FloatLayer(net.out.weight.double().numpy()[..., None], net.out.bias.double().numpy()))
    return fls


@torch.no_grad()
def utterance_inputs(phon, sproj, cluster, tokens, sr, hop):
    """Runtime CPU side: PhonemeNet with the preset style -> durations -> [enc + pos, T] float."""
    tok = torch.as_tensor(tokens, dtype=torch.long)[None]
    st = torch.as_tensor(sdata.CENTROIDS[cluster])[None]
    s_phon, _ = sproj(st)
    feats, log_dur = phon(tok, torch.tensor([len(tokens)]), s_phon, sproj.films(st).get('dur'))
    dur = torch.round(torch.exp(log_dur[0])).clamp(min=1).long().numpy()
    frames = torch.as_tensor(student_frames(dur, sr, hop))
    aligned = torch.repeat_interleave(feats[0], frames, dim=-1)
    pos = position_channels(tok, frames[None], aligned.shape[-1])[0]
    return torch.cat([aligned, pos], 0).double().numpy()


def run_float(fls, x):
    for fl in fls:
        x = kpu.float_layer(fl, x)[1]
    return x


def equalize(fls, calib_maps, voiced_thr=np.log(60.0), logit_clip=8.0):
    """Fold per-channel input scales into layer 0 and per-channel output affines into the last layer.
    Returns (fls', in_scale [C], out_scale [3], out_shift [3])."""
    x = np.concatenate([m.reshape(m.shape[0], -1) for m in calib_maps], 1)
    in_scale = 1.0 / np.maximum(np.abs(x).max(1), 1e-3)
    y = np.concatenate([run_float(fls, m).reshape(3, -1) for m in calib_maps], 1)
    lf0 = y[0][y[0] > voiced_thr]                 # unvoiced frames' log-F0 is unconstrained in training
    lo = np.array([np.percentile(lf0, 0.1), -logit_clip, np.percentile(y[2], 0.01)])
    hi = np.array([np.percentile(lf0, 99.9), logit_clip, np.percentile(y[2], 99.99)])
    out_scale, out_shift = 2.0 / (hi - lo), -(hi + lo) / (hi - lo)       # channel -> [-1, 1]
    fls = copy.deepcopy(fls)
    fls[0].w = fls[0].w / in_scale[None, :, None, None]
    fls[-1].w = fls[-1].w * out_scale[:, None, None, None]
    fls[-1].b = fls[-1].b * out_scale + out_shift
    return fls, in_scale, out_scale, out_shift


def metrics(ref, got):
    """[3, T] float outputs (after smooth_f0) -> cents RMSE and median on frames both call voiced,
    voicing agreement, energy MAE (standardized units)."""
    v = (ref[1] > 0) & (got[1] > 0)
    d = 1200 / np.log(2) * np.abs(ref[0][v] - got[0][v])
    return np.sqrt(np.mean(d ** 2)), np.median(d), np.mean((ref[1] > 0) == (got[1] > 0)), np.abs(ref[2] - got[2]).mean()


def smooth(y):
    return smooth_f0(torch.as_tensor(y)[None]).numpy()[0]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('ckpt')
    ap.add_argument('--manifest', default='corpus_work/manifests/presets_eval.jsonl', help='test utterances')
    ap.add_argument('--calib-manifest', default='corpus_work/manifests/presets_train.jsonl')
    ap.add_argument('--render', default='corpus_work/render')
    ap.add_argument('--calib', type=int, default=30, help='calibration utterances per preset')
    ap.add_argument('--test', type=int, default=20, help='held-out test utterances per preset')
    ap.add_argument('--width', type=int, default=64, help='frames per folded row (incl. 2 x halo)')
    ap.add_argument('--pct', type=float, default=100.0, help='activation range percentile (100 = min/max)')
    ap.add_argument('--bundle', help='write a kpunet board bundle for --bundle-preset')
    ap.add_argument('--bundle-preset', default='deadpan')
    ap.add_argument('--cle', type=float, default=1.0, help='cross-layer equalization alpha into dense layers (omit: none)')
    args = ap.parse_args()

    cfg, phon, f0net, sproj = load(args.ckpt)
    halo = len(f0net.blocks)
    def per_preset(manifest):
        out = {}
        for l in open(manifest, encoding='utf-8'):
            r = json.loads(l)
            if (Path(args.render) / 'feat' / f"{r['utt']}.npz").exists():
                out.setdefault(r['style'], []).append(r)
        return out
    calib_rows, test_rows = per_preset(args.calib_manifest), per_preset(args.manifest)
    for cluster, name in PRESETS.items():
        utts = calib_rows.get(cluster, [])[:args.calib] + test_rows.get(cluster, [])[:args.test]
        net, s_frame = preset_f0net(f0net, sproj, cluster)
        fls = float_layers(net, s_frame)
        xs = [utterance_inputs(phon, sproj, cluster, np.load(Path(args.render) / 'feat' / f"{r['utt']}.npz")['tokens'].astype(np.int64),
                               cfg['sr'], cfg['hop']) for r in utts]
        # conversion check: our float layers vs PyTorch on the same (unfolded, end-padded) input
        x0 = xs[0]
        aligned = np.concatenate([x0[:ENC], np.repeat(s_frame.double().numpy()[:, None], x0.shape[1], 1), x0[ENC:]], 0)
        with torch.no_grad():
            ref_t = net(torch.as_tensor(aligned, dtype=torch.float32)[None])[0].double().numpy()
        conv_err = np.abs(run_float(fls, x0[:, None, :])[:, 0] - ref_t).max()

        maps = [kpu.fold_time(x, args.width, halo) for x in xs]
        fq, in_scale, out_scale, out_shift = equalize(fls, maps[:args.calib])
        calib = [m * in_scale[:, None, None] for m in maps[:args.calib]]
        if args.cle is not None:
            fq = kpu.equalize_chain(fq, calib, args.cle)
        H = max(m.shape[1] for m in maps)
        chain = kpu.compile_chain(fq, calib, H, args.width, args.pct)
        res = []
        for x, m in zip(xs[args.calib:], maps[args.calib:]):
            T = x.shape[1]
            ref = run_float(fls, x[:, None, :])[:, 0]             # float net, zero-padded at the end
            mq = np.zeros((m.shape[0], H, m.shape[2])); mq[:, :m.shape[1]] = m * in_scale[:, None, None]
            y = chain.zq.dq(chain.run(chain.iq.q(mq)))
            got = (kpu.unfold_time(y, T, halo) - out_shift[:, None]) / out_scale[:, None]
            res.append(metrics(smooth(ref), smooth(got)))
        c, med, v, e = np.mean(res, 0)
        print(f'{name}: conversion err {conv_err:.1e}, blob {len(chain.blob)} B, {len(chain.layers)} layers, H {H}; '
              f'int8 vs float on {len(res)} held-out: F0 {c:.1f} cents RMSE ({med:.1f} median), voicing agree {v:.4f}, energy MAE {e:.4f}')
        if args.bundle and name == args.bundle_preset:
            cases = []
            for i, m in enumerate(maps[args.calib:args.calib + 2]):
                mq = np.zeros((m.shape[0], H, m.shape[2])); mq[:, :m.shape[1]] = m * in_scale[:, None, None]
                cases.append((f'f0net {name} utt {i}', chain.iq.q(mq)))
            n = kpu.write_chain_bundle(args.bundle, chain, cases)
            print(f'  wrote {args.bundle}: {n} bytes')


if __name__ == '__main__':
    main()
