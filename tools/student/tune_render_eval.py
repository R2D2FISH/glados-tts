"""TuneNet variants judged on rendered audio, measured like the teacher: each tuner's contour goes through the student
decoder + head (PyTorch), and stonemask on that wav (seeded with the contour, as refine_f0.py did on the teacher's
wav) gives the pitch actually produced. On loud voiced frames: R (cents mod 100 mean resultant length) overall, on
held and moving frames (split by the teacher), and the histogram distance to the teacher. Also writes the wavs, with
the teacher's, for a blind listening page.

    python -m tools.student.tune_render_eval DEC_CKPT OUT_DIR name=TUNE_CKPT ... [--lines 48]
    (name=none: no correction)
"""
import argparse
import json
from pathlib import Path

import numpy as np
import torch
from scipy.io import wavfile

from tools.paths import DATA, fix
from tools.student import packed
from tools.student.data import load_item
from tools.student.k210_f0net import load as load_stage1
from tools.student.model import SpectralHead, make_decoder
from tools.student.train_decoder import Encoder, synth
from tools.student.tune_net import A440, CENTS, TuneGRU, TuneNet, frame_tokens


def load_tuner(path, dev):
    ck = torch.load(Path(path).expanduser(), map_location=dev, weights_only=False)
    a = ck.get('config', {})
    if a.get('arch') == 'gru':
        m = TuneGRU(a['ch'], a['look'], 192 if a.get('phon') else 0)
    else:
        m = TuneNet(a.get('ch', 128))
    m.load_state_dict(ck['model']); return m.to(dev).eval(), bool(a.get('phon'))


def measure(wav, f0e, sr, hop):
    """stonemask on the rendered wav, seeded with the contour it was rendered from -> Hz per frame (0 unvoiced)."""
    import pyworld as pw
    T = f0e.shape[1]
    f0 = np.where(f0e[1] > 0, np.exp(f0e[0]), 0.0).astype(np.float64)
    t = np.arange(T) * hop / sr
    fr = pw.stonemask(wav.astype(np.float64), f0, t, sr)
    ok = (f0 > 0) & (fr > 0) & (np.abs(1200 * np.log2(np.maximum(fr, 1) / np.maximum(f0, 1))) < 200)
    return np.where(ok, fr, f0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('dec_ckpt')
    ap.add_argument('out')
    ap.add_argument('tuners', nargs='+', help='name=checkpoint (or name=none)')
    ap.add_argument('--lines', type=int, default=48)
    args = ap.parse_args()
    dev = 'cuda'
    ck = torch.load(Path(args.dec_ckpt).expanduser(), map_location='cpu', weights_only=False)
    cfg = ck['config']; sr, hop = cfg['sr'], cfg['hop']
    _, phon, _, sproj = load_stage1(cfg['stage1'])
    enc = Encoder(phon.eval(), sproj.eval(), dev)
    dec = make_decoder(cfg).to(dev).eval(); dec.load_state_dict(ck['dec'])
    head = SpectralHead(ch=cfg['ch'], hn_sr=sr, up=cfg.get('head_up', 1)).to(dev).eval(); head.load_state_dict(ck['head'])
    work = Path(fix(cfg['work'])); render = work / 'render'
    ev = [json.loads(l) for l in open(DATA / 'corpus_work/manifests/presets_eval.jsonl')]
    ev = [r for r in ev if packed.exists(render / 'feat' / f"{r['utt']}.npz") and packed.exists(DATA / f"student/f0_refined_relabel/{r['utt']}.npy")]
    ev = ev[::max(1, len(ev) // args.lines)][:args.lines]
    tuners = {}
    for t in args.tuners:
        n, p = t.split('=', 1)
        tuners[n] = None if p == 'none' else load_tuner(p, dev)
    out = Path(args.out); (out / 'audio').mkdir(parents=True, exist_ok=True)
    acc = {n: {k: [] for k in ('all', 'held', 'mov')} for n in [*tuners, 'teacher']}
    rows = []
    with torch.no_grad():
        for li, r in enumerate(ev):
            u = r['utt']
            z = packed.load(render / 'feat' / f'{u}.npz'); f0e = torch.from_numpy(z['f0e'].astype(np.float32))[None].to(dev)
            T = f0e.shape[-1]
            it = load_item(render / 'feat' / f'{u}.npz', sr, hop)
            feats = enc([it])[0]
            ph = torch.zeros(1, feats.shape[0], T, device=dev); m = min(T, feats.shape[1]); ph[0, :, :m] = feats[:, :m]
            tok = torch.from_numpy(frame_tokens(z, T))[None].to(dev)
            ref = packed.load(DATA / f'student/f0_refined_relabel/{u}.npy'); ref = np.pad(ref, (0, max(0, T - len(ref))))[:T]
            cref = (np.log(np.maximum(ref, 1)) - A440) * CENTS
            v = (f0e[0, 1].cpu().numpy() > 0) & (ref > 0)
            e = f0e[0, 2].cpu().numpy()
            loud = v & (e > np.median(e[v])) if v.any() else v
            sl = np.pad(np.abs(cref[2:] - cref[:-2]) / 2, 1, constant_values=1e9) < 10
            held = loud & sl & np.pad(sl[1:], (0, 1)) & np.pad(sl[:-1], (1, 0))
            for k, mk in (('all', loud), ('held', held), ('mov', loud & ~held)):
                acc['teacher'][k].append(cref[mk])
            wavfile.write(out / f'audio/{li}_teacher.wav', sr, packed.read_wav(render / 'wav' / f'{u}.wav')[1])
            for n, tu in tuners.items():
                fe = f0e if tu is None else tu[0].tune(tok, f0e, ph if tu[1] else None)
                y = synth(dec, head, ph, fe, hop, (T - 1) * hop, torch.from_numpy(it.style)[None].to(dev))[0].clamp(-1, 1).cpu().numpy()
                wavfile.write(out / f'audio/{li}_{n}.wav', sr, (y * 32767).astype(np.int16))
                fm = measure(y, fe[0].cpu().numpy(), sr, hop)
                cm = (np.log(np.maximum(fm, 1)) - A440) * CENTS
                for k, mk in (('all', loud), ('held', held), ('mov', loud & ~held)):
                    acc[n][k].append(cm[mk & (fm > 0)])
            rows.append({'utt': u, 'preset': r['style'], 'text': r.get('spoken', '')})
    R = lambda z: abs(np.exp(2j * np.pi * np.concatenate(z) / 100).mean())
    H = lambda z: np.histogram(np.mod(np.concatenate(z) + 50, 100) - 50, 20, (-50, 50))[0] / max(1, sum(map(len, z)))
    res = {}
    for n, a in acc.items():
        res[n] = {'R': round(float(R(a['all'])), 3), 'R_held': round(float(R(a['held'])), 3), 'R_moving': round(float(R(a['mov'])), 3),
                  'hist_tv': round(0.5 * float(np.abs(H(a['all']) - H(acc['teacher']['all'])).sum()), 3)}
        print(n, json.dumps(res[n]), flush=True)
    json.dump({'lines': rows, 'tuners': list(tuners), 'results': res}, open(out / 'results.json', 'w'), indent=1)


if __name__ == '__main__':
    main()
