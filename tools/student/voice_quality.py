"""Voice quality per preset: is the student's grit in the decoder or in what it is fed?

User (2026-10-23): on announcer (_p1) lines the teacher sounds like Portal 1 GLaDOS and the student does not: "a bit
more grit ... less body ... P1 has a purer tone". Three versions of each held-out line:
  teacher   the teacher's own render
  dec_tf    the stage-2 decoder on teacher features (teacher durations, F0, voicing, energy; the preset-conditioned
            stage-1 encoder): the decoder's own sound
  student   the full student (full_student.py; optionally with a melody model and level-conditioned F0Net)
WORLD analysis (pyworld: harvest F0, CheapTrick envelope, D4C aperiodicity) on voiced frames:
  ap_<band>   mean aperiodicity (dB, lower = purer) in 0-1, 1-2.5, 2.5-5, 5-11 kHz
  tilt        envelope slope (dB/octave) from 300 Hz to 5 kHz (more negative = darker / less high-band energy)
  h1h2        level of the 1st minus the 2nd harmonic (dB, higher = breathier / thinner, lower = more pressed)

    python -m tools.student.voice_quality ~/hdd/machine-learning/tts/student/stage2_384x16_ft_energy/step_020000.pt \
        --per-preset 20 --lm ~/hdd/.../prosody_lm_level_hybrid_distill/best.pt --stage1 ~/hdd/.../stage3_level_oracle/epoch_04.pt
"""
import argparse
import json
from collections import defaultdict
from pathlib import Path

import numpy as np
import pyworld
import torch
from scipy.io import wavfile

from tools.student import data as sdata
from tools.student.data import load_item
from tools.student.full_student import Melody, full_student
from tools.student.k210_f0net import load as load_stage1
from tools.student.model import SpectralHead, make_decoder
from tools.student.train_decoder import Encoder, synth, teacher_f0e
from tools.student import packed

BANDS = ((0, 1000), (1000, 2500), (2500, 5000), (5000, 11000))
PRESETS = ('sarcasm', 'announcer', 'deadpan', 'taunt', 'rant')


def analyse(y, sr):
    x = y.astype(np.float64)
    f0, t = pyworld.harvest(x, sr, f0_floor=70, f0_ceil=800, frame_period=5.0)
    sp = pyworld.cheaptrick(x, f0, t, sr)
    ap = pyworld.d4c(x, f0, t, sr)
    v = f0 > 0
    if v.sum() < 10:
        return None
    freqs = np.linspace(0, sr / 2, sp.shape[1])
    apdb = 20 * np.log10(np.maximum(ap[v], 1e-5))
    out = {f'ap_{a // 1000:g}-{b // 1000:g}k': float(apdb[:, (freqs >= a) & (freqs < b)].mean()) for a, b in BANDS}
    spdb = 10 * np.log10(np.maximum(sp[v], 1e-12))
    m = (freqs >= 300) & (freqs <= 5000)
    lo = np.log2(freqs[m])
    out['tilt'] = float(np.polyfit(lo, spdb[:, m].mean(0), 1)[0])
    h = []
    for f, s in zip(f0[v], spdb):
        i1, i2 = int(round(f / freqs[1])), int(round(2 * f / freqs[1]))
        if i2 < len(s):
            h.append(s[i1] - s[i2])
    out['h1h2'] = float(np.mean(h))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('decoder', help='stage-2 checkpoint (dec, head, config, stats)')
    ap.add_argument('--manifest', default='corpus_work/manifests/presets_eval.jsonl')
    ap.add_argument('--render', default='corpus_work/render')
    ap.add_argument('--per-preset', type=int, default=20)
    ap.add_argument('--stage1', help="F0Net checkpoint for the student (default: the decoder config's stage 1)")
    ap.add_argument('--lm', help='prosody_lm checkpoint (then --stage1 is a level-conditioned F0Net)')
    ap.add_argument('--out', help='write the wavs and results.json here')
    ap.add_argument('--cents', type=float, help='full student pitch offset (decoder_f0e); default 0 for a decoder trained '
                    'on its runtime inputs (--f0e-from-feat), else the 45-cent stopgap')
    ap.add_argument('--device', default='cuda')
    args = ap.parse_args()
    dev = torch.device(args.device)
    ck = torch.load(Path(args.decoder).expanduser(), map_location='cpu', weights_only=False)
    cfg = ck['config']
    sr, hop = cfg['sr'], cfg['hop']
    stats = type('S', (), dict(e_mean=ck['stats']['e_mean'], e_std=ck['stats']['e_std']))
    _, phon_e, _, sproj_e = load_stage1(cfg['stage1'])                           # the decoder's encoder; sets centroids
    enc = Encoder(phon_e.eval(), sproj_e.eval(), dev)
    melody = None
    if args.lm:
        from tools.student.eval_f0_words import load as load_coded
        phon, f0net, sproj, codebook, code_dim = load_coded(args.stage1, dev)
        f0net.code_dim = code_dim
        melody = Melody(args.lm, codebook, dev)
    else:
        _, phon, f0net, sproj = load_stage1(args.stage1 or cfg['stage1'])
        phon, f0net, sproj = phon.to(dev), f0net.to(dev), sproj.to(dev)
    dec = make_decoder(cfg).to(dev).eval()
    head = SpectralHead(ch=cfg['ch'], hn_sr=cfg['sr'] if cfg.get('hn') else 0, micro=bool(cfg.get('micro')) or bool(cfg.get('micro_gan')), micro_noise=cfg.get('micro_gan') or 0, up=cfg.get('head_up', 1)).to(dev).eval()
    dec.load_state_dict(ck['dec']); head.load_state_dict(ck['head'])
    rows = [json.loads(l) for l in open(args.manifest, encoding='utf-8')]
    by = defaultdict(list)
    for r in rows:
        if len(by[r['preset']]) < args.per_preset:
            by[r['preset']].append(r)
    out = Path(args.out).expanduser() if args.out else None
    if out:
        for s in ('teacher', 'dec_tf', 'student'):
            (out / s).mkdir(parents=True, exist_ok=True)
    res = defaultdict(lambda: defaultdict(list))
    with torch.no_grad():
        for p, rs in sorted(by.items()):
            for r in rs:
                it = load_item(Path(args.render) / 'feat' / f"{r['utt']}.npz", sr, hop)
                fs, w = packed.read_wav(Path(args.render) / 'wav' / f"{r['utt']}.wav")
                ys = {'teacher': (w.astype(np.float32) / 32768.0, fs)}
                T = int(it.frames.sum())
                y = synth(dec, head, enc([it])[0][None], teacher_f0e(it, stats, cfg.get('f0_refined'))[None].to(dev), hop, (T - 1) * hop,
                          torch.from_numpy(it.style)[None].to(dev))[0]
                ys['dec_tf'] = (y.clamp(-1, 1).cpu().numpy(), sr)
                y, _ = full_student(phon, f0net, sproj, dec, head, it.tokens, sdata.CENTROIDS[r['style']], sr, hop, dev,
                                    melody=melody, cents=args.cents if args.cents is not None else (0.0 if cfg.get('f0e_from_feat') else 45.0))
                ys['student'] = (y, sr)
                for s, (y, fs_) in ys.items():
                    if out:
                        wavfile.write(out / s / f"{r['utt']}.wav", fs_, (np.clip(y, -1, 1) * 32767).astype(np.int16))
                    a = analyse(y, fs_)
                    if a:
                        for k, v in a.items():
                            res[(p, s)][k].append(v)
            print(f'preset {p} done', flush=True)
    keys = list(next(iter(res.values())).keys())
    print(f"{'preset':10s} {'system':8s} " + ' '.join(f'{k:>10s}' for k in keys))
    table = {}
    for p in sorted(by):
        for s in ('teacher', 'dec_tf', 'student'):
            m = {k: float(np.mean(res[(p, s)][k])) for k in keys}
            table[f'{PRESETS[p]}/{s}'] = m
            print(f'{PRESETS[p]:10s} {s:8s} ' + ' '.join(f'{m[k]:10.2f}' for k in keys))
    if out:
        (out / 'results.json').write_text(json.dumps(table, indent=1))


if __name__ == '__main__':
    main()
