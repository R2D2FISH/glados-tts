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


@torch.no_grad()
def export_full(args):
    """The pitch path too: tokens + preset -> PhonemeNet (int8, phon_ref: as the device runs it; student durations) -> F0Net (int8, per preset) -> decoder_f0e ->
    TuneGRU (f32, reading the decoder input map's PhonemeNet codes) -> decoder (int8) -> head. The device gets the F0Net
    input map and the decoder's input map without its 3 F0 channels (it computes and fills them), plus the frame tokens.

    sd/F0Pc.KPN (c = preset cluster): F0Net chain. sd/F0Qc.BIN: 'F0Q2', width, halo, c_in, f32 zq scale, u32 zq zp,
    f32 out_scale [3], out_shift [3] (raw = (dq(y) - out_shift) / out_scale), f32 in_scale [c_in], f32 iq scale, u32 iq zp
    (the input map's quantization: the device builds the maps). Maps are quantized with the f32 scales, as on the device. sd/DECQ.BIN gains (after out_scale) f32
    in_scale [c_in], f32 iq scale, u32 iq zp (the decoder input's quantization, for the F0 channels). sd/TUNEG.BIN:
    pitch_ref.write_tune (its dequantization of the map's PhonemeNet channels included). sd/LINEn.BIN: 'LIN4', T, hop, sr, cluster, H_f0, H_dec, f0 map bytes, dec map bytes, L, then
    u16 phoneme tokens [L] (padded to 4), the F0Net input map, the decoder input map (the device builds both and only checks
    them against these; --tokens-only leaves them out, 0 bytes). ref/F0RAWn.npy, F0En.npy (after
    TuneGRU), PHONQn.npy (u8 [192, T], the map's PhonemeNet codes), TOKn / PHFn / PHDn.npy (PhonemeNet's tokens,
    features [192, L], durations), REFn.RAW. sd/PHONW.BIN: phon_ref.write_phon. The decoder's input quantization is
    calibrated with the untuned contours (TuneGRU needs it first; the tuned ones are within MAX_CORR of them)."""
    from tools.k210.phon_ref import PhonRef, write_phon
    from tools.k210.pitch_ref import TuneGRURef, decoder_f0e as f0e_np, load_gru, write_tune
    from tools.student import packed
    from tools.student import k210_f0net as kf
    from tools.student.data import student_frames
    from tools.student.model import position_channels
    from tools.student.preview import PRESETS
    ck = torch.load(Path(args.ckpt).expanduser(), map_location='cpu', weights_only=False)
    cfg = ck['config']; sr, hop, ch = cfg['sr'], cfg['hop'], cfg['ch']
    stats = type('S', (), dict(e_mean=ck['stats']['e_mean'], e_std=ck['stats']['e_std']))
    cfg1, phon, f0net, sproj = kf.load(cfg['stage1'])
    melody = None
    if args.level:      # the melody path: a level-conditioned F0Net (same PhonemeNet + StyleProj) and the word melody model
        from tools.student.eval_f0_words import load as load_coded
        from tools.student.full_student import Melody
        from tools.k210.web_export import write_melody_q
        cphon, f0net, csp, cb, code_dim = load_coded(args.level, 'cpu')
        assert code_dim == 3
        for a, b in ((phon, cphon), (sproj, csp)):
            assert all(torch.equal(x, y) for x, y in zip(a.state_dict().values(), b.state_dict().values())), 'the level F0Net trained on another stage 1'
        melody = Melody(args.lm, cb, 'cpu')
    if args.dur:        # the adopted 48-wide duration branch (dur_distill.py), with its own per-preset FiLM
        from tools.student.dur_distill import DurNet
        dk = torch.load(Path(args.dur).expanduser(), map_location='cpu', weights_only=False)
        dn = DurNet(phon.dim, dk['config']['width'], dk['config']['blocks']).eval(); dn.load_state_dict(dk['dur'])
        phon.dur_in, phon.dur, phon.dur_out = dn.dur_in, dn.dur, dn.dur_out

        class DurFilm:
            """StyleProj, with the duration branch's FiLM from dn"""
            def __init__(self, sp):
                self.sp = sp

            def __call__(self, st):
                return self.sp(st)

            def __getattr__(self, name):
                return getattr(self.sp, name)

            def eval(self):
                self.sp.eval()
                return self

            def to(self, device):
                self.sp.to(device)
                return self

            def films(self, st):
                return {**self.sp.films(st), 'dur': dn.films(self.sp.mlp(st))}
        sproj = DurFilm(sproj)
    enc = Encoder(phon.eval(), sproj.eval(), 'cpu')
    dec = make_decoder(cfg).eval(); dec.load_state_dict(ck['dec'])
    head = SpectralHead(ch=ch, hn_sr=sr, up=cfg.get('head_up', 1), rank=cfg.get('head_rank', 0)).eval(); head.load_state_dict(ck['head'])
    assert head.down is not None, 'HEAD8.BIN is the low-rank format (train_decoder --head-rank)'
    tsd, tcfg = load_gru(args.tune)
    assert Path(fix(tcfg['phon'])) == Path(fix(cfg['stage1'])), 'TuneGRU trained on another PhonemeNet'
    halo = len(dec.a) + len(dec.b)
    work = Path(fix(cfg['work'])); render = work / 'render'
    rows = lambda m: [json.loads(l) for l in open(DATA / f'corpus_work/manifests/{m}.jsonl')]
    toks = lambda u: packed.load(render / 'feat' / f'{u}.npz')['tokens'].astype(np.int64)

    def qmap(m, in_scale, iq):
        """[C, H, W] inputs -> u8 codes as the device computes them (maps.fill / pitch.quant_in: f32 scales, f64 math)"""
        ins = in_scale.astype(np.float32).astype(np.float64)[:, None, None]
        return np.clip(np.rint(m.astype(np.float64) * ins * np.float64(np.float32(iq.scale)) + iq.zp), 0, 255).astype(np.uint8)

    phon_ref = PhonRef(phon, sproj, kf.sdata.CENTROIDS, sorted(PRESETS))
    phon_out = {}

    def runtime_inputs(tokens, cluster):
        """kf.utterance_inputs with PhonemeNet as the device runs it (phon_ref, int8), also returning the frames and
        the aligned features (the decoder's input)."""
        tok = torch.as_tensor(tokens, dtype=torch.long)[None]
        feats, _, dur = phon_ref(np.asarray(tokens, np.int64), cluster)
        phon_out[(tuple(tokens), cluster)] = (feats, dur)
        frames = torch.as_tensor(student_frames(dur, sr, hop))
        aligned = torch.repeat_interleave(torch.from_numpy(feats), frames, dim=-1)
        pos = position_channels(tok, frames[None], aligned.shape[-1])[0]
        x = [aligned, pos]
        if melody is not None:      # as the device: the melody on its own PhonemeNet features and durations
            s_frame = sproj(torch.as_tensor(kf.sdata.CENTROIDS[cluster])[None])[1][0]
            x.append(melody(np.asarray(tokens, np.int64), frames.numpy(), torch.from_numpy(feats).float(), s_frame)[0].cpu())
        return torch.cat(x, 0).double().numpy(), frames.numpy(), aligned.double().numpy()

    # test lines: one per preset, in the order of PRESETS, the first eval line of each with 2-8 s
    from tools.corpus.hawaiian import normalize_okina
    from tools.corpus.normalize import normalize
    from tools.k210.g2p_check import Core as G2pCore, write_bin as write_g2p
    tests, texts = [], {}
    for cl in PRESETS:
        r = next(r for r in rows('presets_eval') if r['style'] == cl and 2.0 <= r['est_sec'] <= 8.0)
        tests.append((r['utt'], cl, r['spoken']))
        texts[r['utt']] = normalize(normalize_okina(r['text']), nav='nav' in r.get('tags', ()))
    tests = tests[:args.lines]
    out = Path(args.out); sd, ref = out / 'sd', out / 'ref'
    sd.mkdir(parents=True, exist_ok=True); ref.mkdir(parents=True, exist_ok=True)
    # the device G2P (glados-k210/g2p, built for the host): G2P.BIN, and its tokens for each line's text vs the render's
    g2p = G2pCore()
    write_g2p(sd / 'G2P.BIN', g2p.files)
    # F0Net per preset used by the tests, calibrated on that preset's presets_train lines
    f0c, line_in = {}, {}
    for u, cl, _ in tests:
        if cl not in f0c:
            cal = [r['utt'] for r in rows('presets_train') if r['style'] == cl][:max(args.calib, 20)]  # 20: sets the pitch range
            xs = [runtime_inputs(toks(c), cl)[0] for c in cal]
            line_in[u] = runtime_inputs(toks(u), cl)
            f0c[cl] = kf.compile_preset(f0net, sproj, cl, xs + [line_in[u][0]], len(xs), width=64,
                                        max_frames=args.max_frames)
            P = f0c[cl]; chn = P['chain']
            print(f'F0P{cl}: c_in {chn.layers[0].c_in}, map lines {kpu.map_lines(chn.layers[0].c_in, P["H"], P["width"])}', flush=True)
            kpu.write_chain_bundle(str(sd / f'F0P{cl}.KPN'), chn, [])
            (sd / f'F0Q{cl}.BIN').write_bytes(struct.pack('<4IfI', 0x3251_3046, P['width'], P['halo'], chn.layers[0].c_in, chn.zq.scale, chn.zq.zp)
                                              + P['out_scale'].astype('<f4').tobytes() + P['out_shift'].astype('<f4').tobytes()
                                              + P['in_scale'].astype('<f4').tobytes() + struct.pack('<fI', chn.iq.scale, chn.iq.zp))
        else:
            line_in[u] = runtime_inputs(toks(u), cl)
    # pitch path for each test line (host reference of what the device computes)
    f0es = {}
    for u, cl, _ in tests:
        x, frames, aligned = line_in[u]; P = f0c[cl]; chn = P['chain']; T = x.shape[1]
        mq = qmap(kpu.fold_time(x, P['width'], P['halo']), P['in_scale'], chn.iq)
        y = chn.run(np.pad(mq, ((0, 0), (0, P['H'] - mq.shape[1]), (0, 0)), constant_values=chn.iq.zp))[:, :mq.shape[1]]
        raw = ((kpu.unfold_time(chn.zq.dq(y), T, P['halo']) - P['out_shift'][:, None]) / P['out_scale'][:, None]).astype(np.float32)
        tok_f = np.repeat(toks(u), frames)[:T]
        f0es[u] = (raw, f0e_np(raw), tok_f, mq)
    # decoder: calibrated on teacher-aligned lines as before, the test lines' maps set the compiled height
    cal = [r['utt'] for r in rows('presets_train')][::max(1, len(rows('presets_train')) // args.calib)][:args.calib]
    xs = []
    for c in cal:
        it = load_item(render / 'feat' / f'{c}.npz', sr, hop)
        xs.append(torch.cat([enc([it])[0][None], teacher_f0e(it, stats, cfg.get('f0_refined'))[None]], 1)[0].double().numpy())
    xd = {u: np.concatenate([line_in[u][2], f0es[u][1].astype(np.float64)]) for u, _, _ in tests}
    maps = [kpu.fold_time(x, args.width, halo) for x in xs + [xd[u] for u, _, _ in tests]]
    chain, fq, in_scale, out_scale, H = compile_decoder(dec, cfg, float_layers(dec), maps, len(xs), ch, args.width,
                                                         h_min=kpu.fold_rows(args.max_frames, args.width, halo))
    # TuneGRU on the map's PhonemeNet codes (dequantized as the device does), then the tuned contour into the map
    P = line_in[tests[0][0]][2].shape[0]
    tune = TuneGRURef(tsd, tcfg['look'], (1.0 / (in_scale[:P].astype(np.float64) * chain.iq.scale)).astype(np.float32), chain.iq.zp)
    phq = {}
    for u, _, _ in tests:
        raw, dec_f0, tok_f, f0map = f0es[u]
        phq[u] = qmap(line_in[u][2][:, None, :], in_scale[:P], chain.iq)[:, 0, :]
        tuned = tune.tune(phq[u], dec_f0)
        fl = TuneGRURef(tsd, tcfg['look'], np.ones(P, np.float32), 0.0).correction(line_in[u][2].astype(np.float32), dec_f0)
        print(f'{u}: TuneGRU on the codes vs on float features: max |err| {np.abs(tune.correction(phq[u], dec_f0) - fl)[dec_f0[1] > 0].max():.2f} c')
        f0es[u] = (raw, tuned, tok_f, f0map)
        xd[u] = np.concatenate([line_in[u][2], tuned.astype(np.float64)])
    kpu.write_chain_bundle(str(sd / 'DEC.KPN'), chain, [])
    (sd / 'DECQ.BIN').write_bytes(struct.pack('<5IfI', 0x51434544, args.width, halo, chain.layers[0].c_in, ch, chain.zq.scale, chain.zq.zp)
                                  + out_scale.astype('<f4').tobytes() + in_scale.astype('<f4').tobytes()
                                  + struct.pack('<fI', chain.iq.scale, chain.iq.zp))
    # head with int8 projection weights, one scale per output row (mel to the teacher unchanged to 3 decimals vs f32)
    from tools.k210.pitch_ref import quantize_rows
    hd = head_tuple(head, cfg)
    q, qs = quantize_rows(hd[5])
    qd, qds = quantize_rows(head.down.weight[:, :, 0].detach().double().numpy().astype(np.float32))
    wd_ = (qd.astype(np.float32) * qds[:, None]).astype(np.float32)
    hd = (*hd[:5], ((q.astype(np.float32) * qs[:, None]) @ wd_).astype(np.float32), hd[6])  # the reference: their product
    rank = qd.shape[0]
    with open(sd / 'HEAD8.BIN', 'wb') as f:
        # 'HEA9', ch, bins, up, rank, f32 up_dw weight [ch, 3] + bias [ch], f32 down row scale [rank], f32 row scale
        # [4 bins], f32 bias [4 bins], padding to 64 bytes, i8 down [rank, ch], padding to 64, i8 projection [4 bins, rank]
        hdr = struct.pack('<5I', 0x39414548, ch, N_BINS, hd[2], rank)
        pre = hdr + hd[3].astype('<f4').tobytes() + hd[4].astype('<f4').tobytes() + qds.astype('<f4').tobytes() + qs.astype('<f4').tobytes() + hd[6].astype('<f4').tobytes()
        pre += bytes(-len(pre) % 64) + qd.tobytes()
        f.write(pre + bytes(-len(pre) % 64) + q.tobytes())
    (sd / 'TUNEW.BIN').unlink(missing_ok=True)
    write_tune(sd / 'TUNEG.BIN', tune)
    write_phon(sd / 'PHONW.BIN', phon_ref)
    if melody is not None:
        n = write_melody_q(sd / 'MELQ.BIN', sd / 'MELT.BIN', args.lm, cb, sproj, phon_ref, toks(tests[0][0]), tests[0][1], sr, hop)
        print(f'MELQ.BIN: {n} B', flush=True)
    c_in = chain.layers[0].c_in
    for i, (u, cl, text) in enumerate(tests):
        raw, f0e, tok_f, f0map = f0es[u]; T = raw.shape[1]
        xq = qmap(kpu.fold_time(xd[u], args.width, halo), in_scale, chain.iq); Hj = xq.shape[1]
        yq = chain.run(np.pad(xq, ((0, 0), (0, H - Hj), (0, 0)), constant_values=chain.iq.zp))[:, :Hj]
        inv_s = np.float32(1.0 / chain.zq.scale); inv_o = (1.0 / out_scale).astype(np.float32)
        feats = ((kpu.unfold_time(yq, T, halo).astype(np.float32) - np.float32(chain.zq.zp)) * inv_s) * inv_o[:, None]
        y, _ = head_render(hd, (T, hop, sr, feats.T.copy(), f0e, noise_phases(hd[2] * (T - 1) + 1), None))
        (ref / f'REF{i}.RAW').write_bytes((np.clip(y, -1, 1) * 32767).round().astype('<i2').tobytes())
        np.save(ref / f'F0RAW{i}.npy', raw); np.save(ref / f'F0E{i}.npy', f0e); np.save(ref / f'PHONQ{i}.npy', phq[u])
        pf, pd = phon_out[(tuple(toks(u)), cl)]
        np.save(ref / f'TOK{i}.npy', toks(u).astype(np.uint16)); np.save(ref / f'PHF{i}.npy', pf); np.save(ref / f'PHD{i}.npy', pd)
        (ref / f'LINE{i}.TXT').write_text(f'{u}\t{PRESETS[cl]}\t{text}')
        (sd / f'TEXT{i}.TXT').write_text(texts[u], encoding='utf-8')
        g_ipa, g_tok = g2p.text(texts[u])
        g2p_ok = g_tok == list(toks(u))
        xq_dev = xq.copy(); xq_dev[c_in - 3:] = chain.iq.zp                  # the device fills the F0 channels
        img_f0, img_dec = (b'', b'') if args.tokens_only else (kpu.pack(f0map), kpu.pack(xq_dev))
        tk = toks(u).astype('<u2').tobytes(); tk += bytes(-len(tk) % 4)
        with open(sd / f'LINE{i}.BIN', 'wb') as f:
            f.write(struct.pack('<10I', 0x344E494C, T, hop, sr, cl, f0map.shape[1], Hj, len(img_f0), len(img_dec), len(toks(u))))
            f.write(tk); f.write(img_f0); f.write(img_dec)
        print(f'LINE{i}.BIN  {u} ({PRESETS[cl]}): T {T}, F0Net H {f0map.shape[1]}, decoder H {Hj}, {(T - 1) * hop / sr:.2f} s; '
              f'device G2P on TEXT{i}.TXT: {"same tokens" if g2p_ok else "TOKENS DIFFER: " + str(g_ipa)}')
    print(f'F0Net presets {sorted(f0c)}, decoder H {H}; TUNEG.BIN {(sd / "TUNEG.BIN").stat().st_size} B, PHONW.BIN {(sd / "PHONW.BIN").stat().st_size} B')


def compare(out_dir, dev_dir):
    ref = Path(out_dir) / 'ref'
    tune_ref = None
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
        pb = Path(dev_dir) / f'PHON{i}.BIN'
        if pb.exists() and (ref / f'PHF{i}.npy').exists():
            hf, hd = np.load(ref / f'PHF{i}.npy'), np.load(ref / f'PHD{i}.npy'); L = len(hd)
            v = np.frombuffer(pb.read_bytes(), '<f4')
            df, dd = v[:192 * L].reshape(192, L), v[192 * L:].view('<u4')
            print(f'  PhonemeNet ({L} tokens): features vs phon_ref SNR {10 * np.log10((hf ** 2).sum() / max(((df - hf) ** 2).sum(), 1e-30)):.1f} dB, '
                  f'durations differing {int((dd != hd).sum())}')
        fe = Path(dev_dir) / f'F0E{i}.BIN'
        if fe.exists() and (ref / f'F0RAW{i}.npy').exists():
            # pitch stages: the device's F0Net raw vs the host's KPU simulation; decoder_f0e + TuneGRU on the device's own
            # raw vs pitch_ref (the CPU stages alone), and the tuned contour vs the host's end to end
            from tools.k210.pitch_ref import decoder_f0e, read_tune
            if tune_ref is None:
                tune_ref = read_tune(Path(out_dir) / 'sd/TUNEG.BIN')
            h_raw, h_tune = np.load(ref / f'F0RAW{i}.npy'), np.load(ref / f'F0E{i}.npy'); T = h_raw.shape[1]
            raw, dec, tuned = np.frombuffer(fe.read_bytes(), '<f4').reshape(3, 3, T)
            own = tune_ref.tune(np.load(ref / f'PHONQ{i}.npy'), decoder_f0e(raw))
            v = own[1] > 0; c = 1200 / np.log(2)
            print(f'  F0: raw vs host max |err| {np.abs(raw - h_raw).max():.2e}; decoder_f0e vs pitch_ref {np.abs(dec - decoder_f0e(raw)).max():.2e}; '
                  f'TuneGRU vs pitch_ref max {np.abs(tuned[0] - own[0])[v].max() * c:.3f} c; tuned vs host end to end '
                  f'max {np.abs(tuned[0] - h_tune[0])[v].max() * c:.2f} c, voicing flips {int(((tuned[1] > 0) != (h_tune[1] > 0)).sum())}')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('ckpt', nargs='?')
    ap.add_argument('out', nargs='?')
    ap.add_argument('--compare', nargs=2, metavar=('OUT_DIR', 'DEVICE_DIR'))
    ap.add_argument('--lines', type=int, default=3)
    ap.add_argument('--calib', type=int, default=6)
    ap.add_argument('--width', type=int, default=128)
    ap.add_argument('--max-frames', type=int, default=896, help='(--full) chains compiled for lines up to this many frames '
                    '(the device splits longer text): 896 = 9 decoder rows at width 128')
    ap.add_argument('--full', action='store_true', help='the pitch path too (F0Net, decoder_f0e, TuneGRU on the device)')
    ap.add_argument('--tokens-only', action='store_true', help='LINEn.BIN without the host maps (--full)')
    ap.add_argument('--dur', help='(--full) dur_distill.py checkpoint: the trimmed duration branch')
    ap.add_argument('--level', help='(--full) level-conditioned F0Net checkpoint: the melody path (with --lm)')
    ap.add_argument('--lm', help='(--level) prosody_lm checkpoint: MELQ.BIN')
    ap.add_argument('--tune', default=str(DATA / 'student/tune_gru/best.pt'), help='TuneGRU checkpoint (--full)')
    args = ap.parse_args()
    if args.compare:
        compare(*args.compare)
    elif args.full:
        export_full(args)
    else:
        export(args)


if __name__ == '__main__':
    main()
