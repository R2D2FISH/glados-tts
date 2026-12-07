"""The student's conv nets for the browser build (glados-k210/webtts, native backend): F0Net per preset and the decoder
as plain chains of 1-D time convs, run directly over time (no KPU folding or uint8 maps), f32 on the device with
int8 per-output-channel weights in the file. The same deployed, FiLM-folded float layers the KPU compilers start from
(k210_f0net.float_layers, k210_decoder.float_layers), so the web target computes the float model.

    python -m tools.k210.web_export DEC_CKPT OUT_DIR [--stage1 CKPT] [--level LEVEL_F0NET_CKPT --lm PROSODY_LM_CKPT]

OUT_DIR/WF0Pc.BIN (preset c), WDEC.BIN: 'WNT2', n, c_in, c_out, input fake-quant flag, then (flag) f32 lo [c_in],
hi [c_in]; per layer u32 depthwise, k, c_in, c_out, act (0 none, 1 leaky 0.1), output fake-quant flag, f32 lo, hi,
f32 bias [c_out], f16 weights [c_out][c_in or 1][k], padded to 4 bytes. Fake quantization (model.FakeQuant, frozen
ranges): x -> round((x - lo) * 255 / (hi - lo)) clamped to 0..255, back to float; the QAT decoder trained with it after
every layer, so the web build runs it as trained (int8 weights cost F0Net ~8% output error: f16 here).
F0Net inputs: PhonemeNet features 192 + position 4 (+ 3 word-level code channels with --level); decoder inputs:
features 192 + its F0 input 3. Prints each chain's int8-weight error against the float chain on an eval line.

Melody (--level + --lm, full_student.Melody): WF0Lc.BIN, the level-conditioned F0Net (inputs + 3 code channels:
level, word flag, break flag, x CODE_GAIN), and MELO.BIN, the hybrid prosody_lm (non-AR: its constant code embedding
folded into the input bias): 'MEL1', in_dim, d, hidden, n_codes, heads, n_blocks, FIRST, f32 bin, range, gain, n_presets,
then per preset u32 cluster + f32 s_frame [16]; inp W [d][in_dim], b [d]; ln0 w, b; per block u32 kind (0 RWKV, 1
attention) and its tensors in the order written below; ln_out w, b; head W [n_codes][d], b. All f32. MELT.BIN (not
shipped): one eval line's segment rows [S][in_dim] and PyTorch's logits [S][n_codes], for the native check.
"""
import argparse
import json
import struct
from pathlib import Path

import numpy as np
import torch

from tools.paths import DATA, fix
from tools.student import k210_f0net as kf
from tools.student import packed
from tools.student.k210_decoder import float_layers as dec_float_layers
from tools.student.model import make_decoder, style_channels
from tools.student.preview import PRESETS


def taps(fl):
    """kpu.FloatLayer [oc, ic|1, k, k] (time along the middle row) -> [oc, ic|1, k]"""
    k = fl.w.shape[-1]
    return fl.w[:, :, k // 2, :]


def quant(w):
    s = np.abs(w).reshape(w.shape[0], -1).max(1) / 127.0
    s = np.where(s > 0, s, 1.0)
    return np.clip(np.rint(w / s[:, None, None]), -127, 127).astype(np.int8), s.astype(np.float32)


def write_net(path, fls, fq_in=None, fq=None):
    """fq_in: (lo [c_in], hi [c_in]) or None; fq: per layer (lo, hi) or None"""
    c_in = taps(fls[0]).shape[1]
    out = bytearray(b'WNT2' + struct.pack('<4I', len(fls), c_in, fls[-1].w.shape[0], fq_in is not None))
    if fq_in is not None:
        out += np.asarray(fq_in[0], np.float32).tobytes() + np.asarray(fq_in[1], np.float32).tobytes()
    for i, fl in enumerate(fls):
        w = taps(fl)
        q = fq[i] if fq else None
        out += struct.pack('<6I', int(fl.depthwise), w.shape[2], w.shape[1] if not fl.depthwise else w.shape[0], w.shape[0],
                           {'none': 0, 'leaky': 1}[fl.act], q is not None)
        out += struct.pack('<2f', *(q if q is not None else (0.0, 0.0)))
        out += fl.b.astype(np.float32).tobytes() + w.astype(np.float16).tobytes()
        while len(out) % 4:
            out.append(0)
    Path(path).write_bytes(out)
    return len(out)


def fake_quant(x, lo, hi):
    lo, hi = np.asarray(lo, np.float64), np.asarray(hi, np.float64)
    if lo.ndim:
        lo, hi = lo[:, None], hi[:, None]
    sc = 255.0 / np.maximum(hi - lo, 1e-6)
    return np.clip(np.round((x - lo) * sc), 0, 255) / sc + lo


def decoder_fq(dec):
    """The QAT decoder's frozen ranges in chain order: input (per channel), then each layer's output"""
    if dec.fq_in is None:
        return None, None
    g = lambda f: (float(f.lo[0]), float(f.hi[0]))
    fq = [g(dec.fq_inp)]
    for blk in list(dec.a) + list(dec.b):
        fq += [g(blk.fq[0]), g(blk.fq[1])]
    return (dec.fq_in.lo.numpy(), dec.fq_in.hi.numpy()), fq


def run(fls, x, int8=False, fq_in=None, fq=None, f16=False):
    """[C, T] float through the chain over time (zero padding at the line's ends)"""
    if fq_in is not None:
        x = fake_quant(x, *fq_in)
    for i, fl in enumerate(fls):
        w = taps(fl).astype(np.float64)
        if int8:
            q, s = quant(w)
            w = q.astype(np.float64) * s[:, None, None]
        if f16:
            w = w.astype(np.float16).astype(np.float64)
        k = w.shape[2]; p = k // 2
        xp = np.pad(x, ((0, 0), (p, p)))
        T = x.shape[1]
        if fl.depthwise:
            y = sum(w[:, 0, j, None] * xp[:, j:j + T] for j in range(k))
        else:
            y = sum(w[:, :, j] @ xp[:, j:j + T] for j in range(k))
        y = y + fl.b[:, None]
        x = np.where(y > 0, y, 0.1 * y) if fl.act == 'leaky' else y
        if fq and fq[i] is not None:
            x = fake_quant(x, *fq[i])
    return x


def write_melody(path, test_path, lm_ckpt, codebook, sproj, phon, tokens, sr, hop):
    from tools.student.full_student import Melody
    from tools.student.prosody_codes import FIRST, segments
    from tools.student.prosody_lm import AttnBlock, Block
    from tools.student.train_swapd import CODE_GAIN
    from tools.student.data import student_frames
    mel = Melody(lm_ckpt, codebook, 'cpu')
    lm = mel.lm
    assert lm.arch == 'hybrid' and not lm.ar and not lm.prefill and lm.dcode_emb is None and lm.deliv is None and lm.peak is None and mel.crf is None
    f32 = lambda t: t.detach().double().numpy().astype(np.float32).tobytes()
    d, in_dim = lm.inp.out_features, lm.inp.in_features - lm.code.embedding_dim
    hidden = lm.blocks[0].ffn.k.out_features
    out = bytearray(b'MEL1' + struct.pack('<7I', in_dim, d, hidden, lm.n_codes, lm.blocks[1].att.num_heads, len(lm.blocks), FIRST))
    out += struct.pack('<3f', float(codebook['bin']), float(codebook['range']), float(CODE_GAIN))
    out += struct.pack('<I', len(PRESETS))
    with torch.no_grad():
        for c in sorted(PRESETS):
            out += struct.pack('<I', c) + f32(sproj(torch.as_tensor(kf.sdata.CENTROIDS[c])[None])[1][0])
        W = lm.inp.weight
        b = lm.inp.bias + W[:, in_dim:] @ lm.code.weight[lm.n_codes]      # the constant "no code" embedding
        out += f32(W[:, :in_dim]) + f32(b) + f32(lm.ln0.weight) + f32(lm.ln0.bias)
        for blk in lm.blocks:
            if isinstance(blk, AttnBlock):
                a = blk.att
                out += struct.pack('<I', 1) + b''.join(f32(t) for t in (blk.ln1.weight, blk.ln1.bias, blk.ln2.weight, blk.ln2.bias,
                    a.in_proj_weight, a.in_proj_bias, a.out_proj.weight, a.out_proj.bias, blk.ffn[0].weight, blk.ffn[0].bias, blk.ffn[2].weight, blk.ffn[2].bias))
            else:
                assert isinstance(blk, Block)
                t, f = blk.att, blk.ffn
                out += struct.pack('<I', 0) + b''.join(f32(x) for x in (blk.ln1.weight, blk.ln1.bias, blk.ln2.weight, blk.ln2.bias,
                    t.mix_k, t.mix_v, t.mix_r, t.decay, t.first, t.k.weight, t.v.weight, t.r.weight, t.o.weight,
                    f.mix_k, f.mix_r, f.k.weight, f.v.weight, f.r.weight))
        out += f32(lm.ln_out.weight) + f32(lm.ln_out.bias) + f32(lm.head.weight) + f32(lm.head.bias)
        Path(path).write_bytes(out)
        # test vector: preset 0's rows for the eval line, as Melody.__call__ builds them, and the logits
        st = torch.as_tensor(kf.sdata.CENTROIDS[0])[None]
        s_phon, s_frame = sproj(st)
        feats, log_dur = phon(torch.as_tensor(tokens)[None], torch.tensor([len(tokens)]), s_phon, sproj.films(st).get('dur'))
        frames = student_frames(torch.round(torch.exp(log_dur[0])).clamp(min=1).long().numpy(), sr, hop)
        segs = segments(np.asarray(tokens)); e = np.r_[0, np.cumsum(frames)]
        rows = torch.stack([torch.cat([feats[0][:, a_:b_].mean(1), s_frame[0], torch.tensor([np.log(max(e[b_] - e[a_], 1)) / 3, float(w)])])
                            for a_, b_, w in segs])[None].float()
        lo = lm(rows, torch.full((1, len(segs)), lm.n_codes, dtype=torch.long), [len(segs)])[0]
        Path(test_path).write_bytes(struct.pack('<3I', len(segs), in_dim, lm.n_codes) + f32(rows[0]) + f32(lo))
    return len(out), len(segs)


def write_melody_q(path, test_path, lm_ckpt, codebook, sproj, phon_ref, tokens, cluster, sr, hop):
    """MELQ.BIN for the board's AI SRAM (ttsrun/src/melody.rs): as MEL1, but matrices as f16 with rows padded to 8 bytes
    (word codes 99.9% as f32 over 400 lines; int8 per row 96%), and everything 8-aligned. MELT.BIN: rows + logits for the
    first test line, on the device's PhonemeNet."""
    from tools.student.full_student import Melody
    from tools.student.prosody_codes import FIRST, segments
    from tools.student.prosody_lm import AttnBlock, Block
    from tools.student.train_swapd import CODE_GAIN
    from tools.student.data import student_frames
    mel = Melody(lm_ckpt, codebook, 'cpu')
    lm = mel.lm
    assert lm.arch == 'hybrid' and not lm.ar and not lm.prefill and lm.dcode_emb is None and lm.deliv is None and lm.peak is None and mel.crf is None
    d, in_dim = lm.inp.out_features, lm.inp.in_features - lm.code.embedding_dim
    hidden = lm.blocks[0].ffn.k.out_features
    out = bytearray(b'MELQ' + struct.pack('<7I', in_dim, d, hidden, lm.n_codes, lm.blocks[1].att.num_heads, len(lm.blocks), FIRST))
    out += struct.pack('<3f', float(codebook['bin']), float(codebook['range']), float(CODE_GAIN))
    out += struct.pack('<I', len(PRESETS))

    def v(t):       # f32 vector, 8-aligned
        nonlocal out
        out += t.detach().double().numpy().astype('<f4').tobytes()
        out += bytes(-len(out) % 8)

    def m(t):       # f16 matrix, each row 8-aligned
        nonlocal out
        a = t.detach().double().numpy().astype('<f2')
        out += b''.join(r.tobytes() + bytes(-a.shape[1] * 2 % 8) for r in a)

    out += bytes(-len(out) % 8)
    with torch.no_grad():
        for c in sorted(PRESETS):
            out += struct.pack('<I', c)
            out += bytes(-len(out) % 8)
            v(sproj(torch.as_tensor(kf.sdata.CENTROIDS[c])[None])[1][0])
        W = lm.inp.weight
        m(W[:, :in_dim]); v(lm.inp.bias + W[:, in_dim:] @ lm.code.weight[lm.n_codes]); v(lm.ln0.weight); v(lm.ln0.bias)
        for blk in lm.blocks:
            out += struct.pack('<Q', isinstance(blk, AttnBlock))
            v(blk.ln1.weight); v(blk.ln1.bias); v(blk.ln2.weight); v(blk.ln2.bias)
            if isinstance(blk, AttnBlock):
                a = blk.att
                m(a.in_proj_weight); v(a.in_proj_bias); m(a.out_proj.weight); v(a.out_proj.bias)
                m(blk.ffn[0].weight); v(blk.ffn[0].bias); m(blk.ffn[2].weight); v(blk.ffn[2].bias)
            else:
                assert isinstance(blk, Block)
                t, f = blk.att, blk.ffn
                for x in (t.mix_k, t.mix_v, t.mix_r, t.decay, t.first):
                    v(x)
                for x in (t.k.weight, t.v.weight, t.r.weight, t.o.weight):
                    m(x)
                v(f.mix_k); v(f.mix_r); m(f.k.weight); m(f.v.weight); m(f.r.weight)
        v(lm.ln_out.weight); v(lm.ln_out.bias); m(lm.head.weight); v(lm.head.bias)
        Path(path).write_bytes(out)
        s_frame = sproj(torch.as_tensor(kf.sdata.CENTROIDS[cluster])[None])[1][0]
        feats, _, dur = phon_ref(np.asarray(tokens, np.int64), cluster)
        feats = torch.from_numpy(feats).float()
        segs = segments(np.asarray(tokens)); e = np.r_[0, np.cumsum(student_frames(dur, sr, hop))]
        rows = torch.stack([torch.cat([feats[:, a_:b_].mean(1), s_frame, torch.tensor([np.log(max(e[b_] - e[a_], 1)) / 3, float(w)])])
                            for a_, b_, w in segs])[None].float()
        lo = lm(rows, torch.full((1, len(segs)), lm.n_codes, dtype=torch.long), [len(segs)])[0]
        f32 = lambda t: t.detach().double().numpy().astype('<f4').tobytes()
        Path(test_path).write_bytes(struct.pack('<4I', len(segs), in_dim, lm.n_codes, cluster) + f32(rows[0]) + f32(lo))
    return len(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('decoder')
    ap.add_argument('out')
    ap.add_argument('--stage1', help="stage-1 checkpoint for F0Net (default: the decoder's)")
    ap.add_argument('--level', help='level-conditioned F0Net (train_swapd --codes) for the melody path')
    ap.add_argument('--lm', help='prosody_lm checkpoint (hybrid) picking the word levels')
    ap.add_argument('--fq', action='store_true', help="keep a QAT decoder's fake quantization (default: plain float)")
    args = ap.parse_args()
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    ck = torch.load(Path(args.decoder).expanduser(), map_location='cpu', weights_only=False)
    cfg = ck['config']; sr, hop = cfg['sr'], cfg['hop']
    _, phon, f0net, sproj = kf.load(args.stage1 or cfg['stage1'])
    dec = make_decoder(cfg).eval(); dec.load_state_dict(ck['dec'])
    r = next(json.loads(l) for l in open(DATA / 'corpus_work/manifests/presets_eval.jsonl'))
    tokens = packed.load(DATA / 'corpus_work/render/feat' / f"{r['utt']}.npz")['tokens'].astype(np.int64)
    rel = lambda a, b: float(np.sqrt(((a - b) ** 2).mean() / max((b ** 2).mean(), 1e-12)))
    for c in sorted(PRESETS):
        net, s_frame = kf.preset_f0net(f0net, sproj, c)
        fls = kf.float_layers(net, s_frame)
        n = write_net(out / f'WF0P{c}.BIN', fls)
        x = kf.utterance_inputs(phon, sproj, c, tokens, sr, hop)
        ref = run(fls, x)
        # the chain vs F0Net itself (PyTorch, style channels and FiLM live)
        with torch.no_grad():
            st = torch.as_tensor(kf.sdata.CENTROIDS[c])[None]
            s_frame = sproj(st)[1]
            T = x.shape[1]
            xin = torch.cat([torch.from_numpy(x[:192]).float()[None], style_channels(s_frame, T), torch.from_numpy(x[192:]).float()[None]], 1)
            pt = f0net(xin, sproj.films(st).get('f0'))[0].double().numpy()
        print(f'WF0P{c}.BIN: {len(fls)} layers, {n} B; chain vs PyTorch rel err {rel(ref, pt):.2e}; f16 weights {rel(run(fls, x, f16=True), ref):.2e} (int8 would be {rel(run(fls, x, True), ref):.4f})', flush=True)
    if args.level:
        from tools.student.eval_f0_words import load as load_coded
        cphon, cf0, csp, cb, code_dim = load_coded(args.level, 'cpu')
        assert code_dim == 3
        for c in sorted(PRESETS):
            net, s_frame = kf.preset_f0net(cf0, csp, c)
            n = write_net(out / f'WF0L{c}.BIN', kf.float_layers(net, s_frame))
            print(f'WF0L{c}.BIN: {n} B (inputs {kf.float_layers(net, s_frame)[0].w.shape[1]})', flush=True)
        if args.lm:
            n, ns = write_melody(out / 'MELO.BIN', out / 'MELT.BIN', args.lm, cb, csp, cphon, tokens, sr, hop)
            print(f'MELO.BIN: {n} B; MELT.BIN test vector: {ns} segments', flush=True)
    fls = dec_float_layers(dec)
    fq_in, fq = decoder_fq(dec)
    if not args.fq:   # the QAT decoder scores the same in plain float (val mel 1.624 vs 1.629 as trained, 40 lines)
        fq_in, fq = None, None
    n = write_net(out / "WDEC.BIN", fls, fq_in, fq)
    # the chain vs the decoder module on a real input (features + F0 input of the eval line)
    x = kf.utterance_inputs(phon, sproj, 2, tokens, sr, hop)[:192]
    f0e = np.stack([np.full(x.shape[1], np.log(180.0)), np.ones(x.shape[1]), np.zeros(x.shape[1])])
    xin = np.concatenate([x, f0e])
    ref = run(fls, xin, fq_in=fq_in, fq=fq)
    with torch.no_grad():
        pt = dec.float()(torch.from_numpy(x).float()[None], torch.from_numpy(f0e).float()[None], None)[0].double().numpy()
    fl16 = run(fls, xin, fq_in=fq_in, fq=fq, f16=True)
    print(f'WDEC.BIN: {len(fls)} layers, {n} B, fake quant {"on" if fq else "off"}; chain vs PyTorch rel err {rel(ref, pt):.2e}; '
          f'f16 weights {rel(fl16, ref):.2e}; without the fake quant {rel(run(fls, xin), pt):.3f}', flush=True)


if __name__ == '__main__':
    main()
