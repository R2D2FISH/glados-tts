"""Smoke test of the untrained student skeleton (docs/SPEC.md, "Smoke test").

    python -m tools.student.smoke --out ~/hdd/machine-learning/tts/student/smoke --nncase

Builds the Student at the starting sizes with random weights and random BN
statistics, checks that deploy() (BN folding + RepDW reparameterization) leaves
the outputs unchanged and that chunked synthesis matches whole-utterance
synthesis, exports PhonemeNet / F0Net / DecoderNet to ONNX (1-D layout for the
Pi, [N, C, 1, T] 3x3 layout for the K210) and the float SpectralHead as .npz,
audits the accelerator networks' ops, and times one thread of ONNX Runtime plus
the float CPU stages (F0 smoothing, head) for Pi 24 kHz / hop 256 and K210
16 kHz / hop 128. --nncase also compiles the two K210 networks (env nncase-k210).
"""
import argparse
import json
import subprocess
import time
from pathlib import Path

import numpy as np
import torch

from tools.student.model import F0_OUT, Student, deploy, smooth_f0, to_k210_layout

ACCEL_OPS = {'Conv', 'Relu', 'LeakyRelu', 'Add', 'Concat', 'Resize', 'Slice', 'Identity'}
NNCASE_PY = Path('~/miniconda3/envs/nncase-k210/bin/python').expanduser()


def params(m):
    return sum(p.numel() for p in m.parameters())


def export(model, args, path, names, dynamic):
    torch.onnx.export(model, args, str(path), input_names=names[0], output_names=names[1],
                      dynamic_axes=dynamic, opset_version=17, dynamo=False)


def ops(path):
    import onnx
    return sorted({n.op_type for n in onnx.load(str(path)).graph.node})


def session(path):
    import onnxruntime as ort
    so = ort.SessionOptions()
    so.intra_op_num_threads = so.inter_op_num_threads = 1
    return ort.InferenceSession(str(path), so, providers=['CPUExecutionProvider'])


def bench(fn, runs=20):
    fn()
    t0 = time.perf_counter()
    for _ in range(runs):
        fn()
    return (time.perf_counter() - t0) / runs


def randomize_bn(model):
    for b in model.modules():
        if isinstance(b, torch.nn.BatchNorm1d):
            b.running_mean.uniform_(-0.1, 0.1); b.running_var.uniform_(0.5, 1.5)
            b.weight.data.uniform_(0.5, 1.5); b.bias.data.uniform_(-0.1, 0.1)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--block', choices=['dense', 'rep'], default='rep')
    ap.add_argument('--dec-blocks', type=int, default=12)
    ap.add_argument('--dec-ch', type=int, default=256)
    ap.add_argument('--updown', action='store_true')
    ap.add_argument('--chunk-sec', type=float, default=1.0)
    ap.add_argument('--nncase', action='store_true', help='compile F0Net and DecoderNet for the K210')
    args = ap.parse_args()
    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    kw = dict(block=args.block, dec_blocks=args.dec_blocks, dec_ch=args.dec_ch, updown=args.updown)
    torch.manual_seed(0)
    st = Student(**kw).eval()
    randomize_bn(st)
    report = {'params': {k: params(getattr(st, k)) for k in ('phoneme', 'f0', 'decoder', 'head')}}
    rf = st.f0.receptive_field() + st.decoder.receptive_field() - 1
    report['receptive_field_frames'] = rf

    x = torch.randn(1, 192, 200)
    with torch.no_grad():
        def frame_path(m, a):
            return m.head(m.decoder(a, smooth_f0(m.f0(a))))
        ref = frame_path(st, x)
        deploy(st)
        report['deploy_max_err'] = float((frame_path(st, x) - ref).abs().max())
        full = frame_path(st, x)
        ctx = rf // 2 + 3                         # + the smoothing taps
        a, b = 60, 140
        part = frame_path(st, x[..., a - ctx:b + ctx])[..., ctx:ctx + (b - a)]
        report['chunk_max_err'] = float((part - full[..., a:b]).abs().max())
        report['chunk_context_frames'] = ctx

    tok = torch.randint(0, 178, (1, 40))
    f0e = torch.randn(1, F0_OUT, 200)
    export(st.phoneme, (tok,), out / 'phoneme_net.onnx', (['tokens'], ['feats', 'log_dur']),
           {'tokens': {1: 'L'}, 'feats': {2: 'L'}, 'log_dur': {1: 'L'}})
    export(st.f0, (x,), out / 'f0_net.onnx', (['aligned'], ['f0e']), {'aligned': {2: 'T'}, 'f0e': {2: 'T'}})
    export(st.decoder, (x, f0e), out / 'decoder_net.onnx', (['aligned', 'f0e'], ['feats']),
           {'aligned': {2: 'T'}, 'f0e': {2: 'T'}, 'feats': {2: 'T'}})
    np.savez(out / 'spectral_head.npz', weight=st.head.proj.weight.detach().numpy()[:, :, 0],
             bias=st.head.proj.bias.detach().numpy())
    kf0, kdec = to_k210_layout(st.f0), to_k210_layout(st.decoder)     # last use of st
    export(kf0, (x[:, :, None, :],), out / 'f0_net_k210.onnx', (['aligned'], ['f0e']), None)
    export(kdec, (x[:, :, None, :], f0e[:, :, None, :]), out / 'decoder_net_k210.onnx', (['aligned', 'f0e'], ['feats']), None)

    names = ('phoneme_net', 'f0_net', 'decoder_net', 'f0_net_k210', 'decoder_net_k210')
    report['ops'] = {n: ops(out / f'{n}.onnx') for n in names}
    report['accelerator_ops_not_allowed'] = sorted(
        (set(report['ops']['f0_net_k210']) | set(report['ops']['decoder_net_k210'])) - ACCEL_OPS)

    # speed: one second of speech per chunk, one thread; the CPU stages in numpy/torch float
    head = np.load(out / 'spectral_head.npz')
    sf0, sdec = session(out / 'f0_net.onnx'), session(out / 'decoder_net.onnx')
    timing = {}
    for name, sr, hop in (('pi_24k_hop256', 24000, 256), ('k210_16k_hop128', 16000, 128)):
        fps = sr / hop
        T = int(round(fps * args.chunk_sec)) + 2 * ctx
        al = np.random.randn(1, 192, T).astype(np.float32)
        t_f0 = bench(lambda: sf0.run(None, {'aligned': al}))
        fe = smooth_f0(torch.from_numpy(sf0.run(None, {'aligned': al})[0])).numpy()
        t_dec = bench(lambda: sdec.run(None, {'aligned': al, 'f0e': fe}))
        feats = sdec.run(None, {'aligned': al, 'f0e': fe})[0][0]
        t_head = bench(lambda: head['weight'] @ feats + head['bias'][:, None])
        timing[name] = {'frames_per_sec': round(fps, 1), 'chunk_frames': T,
                        'f0_net_rtf': round(t_f0 / args.chunk_sec, 4), 'decoder_net_rtf': round(t_dec / args.chunk_sec, 4),
                        'float_head_rtf': round(t_head / args.chunk_sec, 4),
                        'float_head_mmac_per_sec': round(head['weight'].size * fps / 1e6, 1)}
    sp = session(out / 'phoneme_net.onnx')
    tk = np.random.randint(0, 178, (1, 15)).astype(np.int64)
    timing['phoneme_net_sec_per_sec_of_speech'] = round(bench(lambda: sp.run(None, {'tokens': tk})), 5)
    report['x86_single_thread'] = timing

    if args.nncase:
        script = Path(__file__).with_name('k210_compile.py')
        report['k210'] = {}
        for n in ('f0_net_k210', 'decoder_net_k210'):
            d = out / f'{n}_dump'
            d.mkdir(exist_ok=True)
            r = subprocess.run([str(NNCASE_PY), str(script), str(out / f'{n}.onnx'), str(d)], capture_output=True, text=True)
            size = next((int(l.split()[-1]) for l in r.stdout.splitlines() if l.startswith('kmodel bytes')), None)
            report['k210'][n] = {'kmodel_bytes': size, 'ok': r.returncode == 0}
    (out / 'report.json').write_text(json.dumps(report, indent=1))
    print(json.dumps({k: v for k, v in report.items() if k != 'ops'}, indent=1))


if __name__ == '__main__':
    main()
