"""Smoke test of the untrained student skeleton (docs/student-spec.md, "Smoke test").

    python -m tools.student.smoke --out ~/hdd/machine-learning/tts/student/smoke

Builds PhonemeNet and FrameNet at the starting sizes with random weights, folds
batch norm, exports ONNX (1-D layout for the Pi, [N, C, 1, T] 3x3 layout for the
K210), audits every frame-rate op against the allowlist, checks chunked
synthesis against whole-utterance synthesis, and times ONNX Runtime with one
thread for Pi 24 kHz / hop 256 and K210 16 kHz / hop 128.
"""
import argparse
import json
import time
from pathlib import Path

import numpy as np
import torch

from tools.student.model import FrameNet, PhonemeNet, fold_bn, to_k210_layout

FRAME_OPS = {'Conv', 'Relu', 'LeakyRelu', 'Add', 'Concat', 'Resize', 'Slice', 'Identity'}   # Resize/Slice: up/down pair


def params(m):
    return sum(p.numel() for p in m.parameters())


def export(model, args, path, names, dynamic):
    torch.onnx.export(model, args, str(path), input_names=names[0], output_names=names[1],
                      dynamic_axes=dynamic, opset_version=17, dynamo=False)


def ops(path):
    import onnx
    return sorted({n.op_type for n in onnx.load(str(path)).graph.node})


def time_onnx(path, feeds, runs=20):
    import onnxruntime as ort
    so = ort.SessionOptions()
    so.intra_op_num_threads = so.inter_op_num_threads = 1
    s = ort.InferenceSession(str(path), so, providers=['CPUExecutionProvider'])
    s.run(None, feeds)
    t0 = time.perf_counter()
    for _ in range(runs):
        s.run(None, feeds)
    return (time.perf_counter() - t0) / runs


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--updown', action='store_true', help='decoder with one stride-2 down / nearest up pair')
    ap.add_argument('--dec-blocks', type=int, default=12)
    ap.add_argument('--chunk-sec', type=float, default=1.0)
    ap.add_argument('--block', choices=['dense', 'dws'], default='dense')
    ap.add_argument('--no-residual', action='store_true', help='plain chain (as exported after reparameterization)')
    ap.add_argument('--dec-dim', type=int, default=256)
    args = ap.parse_args()
    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    torch.manual_seed(0)
    fkw = dict(dec_blocks=args.dec_blocks, updown=args.updown, block=args.block, residual=not args.no_residual,
               dec_dim=args.dec_dim)
    pn, fn = PhonemeNet().eval(), FrameNet(**fkw).eval()
    for m in (pn, fn):          # random BN statistics, so folding is actually exercised
        for b in m.modules():
            if isinstance(b, torch.nn.BatchNorm1d):
                b.running_mean.uniform_(-0.1, 0.1); b.running_var.uniform_(0.5, 1.5)
    report = {'params': {'phoneme_net': params(pn), 'frame_net': params(fn)},
              'receptive_field_frames': fn.receptive_field()}

    # batch-norm folding must not change the output
    x = torch.randn(1, 192, 200)
    with torch.no_grad():
        ref = fn(x)[1]
        fold_bn(fn); fold_bn(pn)
        report['bn_fold_max_err'] = float((fn(x)[1] - ref).abs().max())

    # chunked synthesis matches whole-utterance synthesis away from chunk edges
    rf = fn.receptive_field()
    with torch.no_grad():
        full = fn(x)[1]
        ctx = rf // 2 + 1
        a, b = 60, 140
        part = fn(x[..., a - ctx:b + ctx])[1][..., ctx:ctx + (b - a)]
        report['chunk_max_err'] = float((part - full[..., a:b]).abs().max())
        report['chunk_context_frames'] = ctx

    tok = torch.randint(0, 178, (1, 40))
    export(pn, (tok,), out / 'phoneme_net.onnx', (['tokens'], ['feats', 'log_dur']),
           {'tokens': {1: 'L'}, 'feats': {2: 'L'}, 'log_dur': {1: 'L'}})
    export(fn, (x,), out / 'frame_net.onnx', (['aligned'], ['f0e', 'head']),
           {'aligned': {2: 'T'}, 'f0e': {2: 'T'}, 'head': {2: 'T'}})
    k = to_k210_layout(fold_bn(FrameNet(**fkw).eval()))
    export(k, (x[:, :, None, :],), out / 'frame_net_k210.onnx', (['aligned'], ['f0e', 'head']), None)

    report['ops'] = {'phoneme_net': ops(out / 'phoneme_net.onnx'), 'frame_net': ops(out / 'frame_net.onnx'),
                     'frame_net_k210': ops(out / 'frame_net_k210.onnx')}
    report['frame_ops_not_allowed'] = sorted(set(report['ops']['frame_net_k210']) - FRAME_OPS)

    # speed: one second of speech in chunks, single thread
    timing = {}
    for name, sr, hop in (('pi_24k_hop256', 24000, 256), ('k210_16k_hop128', 16000, 128)):
        fps = sr / hop
        T = int(round(fps * args.chunk_sec)) + 2 * ctx
        t = time_onnx(out / 'frame_net.onnx', {'aligned': np.random.randn(1, 192, T).astype(np.float32)})
        timing[name] = {'frames_per_sec': round(fps, 1), 'chunk_frames': T,
                        'frame_net_rtf': round(t / args.chunk_sec, 4)}
    tp = time_onnx(out / 'phoneme_net.onnx', {'tokens': np.random.randint(0, 178, (1, 15)).astype(np.int64)})
    timing['phoneme_net_sec_per_sec_of_speech'] = round(tp, 5)       # ~15 phonemes per second of speech
    report['x86_single_thread'] = timing
    report['frame_net_macs_per_frame'] = sum(m.weight.numel() for m in fn.modules() if isinstance(m, torch.nn.Conv1d))
    (out / 'report.json').write_text(json.dumps(report, indent=1))
    print(json.dumps(report, indent=1))


if __name__ == '__main__':
    main()
