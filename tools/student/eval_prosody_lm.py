"""Score prosody_lm checkpoints in cents on the held-out lines (level codes): free-running greedy picks vs the
teacher's word levels, and the spread of word-to-word moves. Reference, the teacher vs its own 0.9x/1.1x renders of
the same line: mean |word level diff| 80 cents, same 50-cent bin 21%, within one bin 57%. Pattern measures (what
matters, per the user: the shape of the bins through the sentence): per-sentence correlation of the word-level
sequences, agreement in the direction of word-to-word moves (up / down / level within half a bin), mean error with
the sentence offset removed, and the spread of word-to-word moves; --teacher prints the same for the teacher's own
0.9x render against its 1.0x one.

    python -m tools.student.eval_prosody_lm ~/hdd/machine-learning/tts/student/prosody_lm_level_ar/best.pt ...
"""
import argparse
import pickle
from pathlib import Path

import numpy as np
import torch

from tools.student.data import load_split
from tools.student.k210_f0net import load as load_stage1
from tools.student.prosody_codes import FIRST
from tools.student.prosody_lm import ProsodyLM, WordCRF, make_batch, segment_features
from tools.student import packed


def pattern(t, q, sp, corr, dirs, oerr, half_bin=25.0):
    dt, dq = torch.diff(t), torch.diff(q)
    sp.append((dq.std() / dt.std().clamp(min=1)).item())
    if t.std() > 0 and q.std() > 0:
        corr.append(torch.corrcoef(torch.stack([t, q]))[0, 1].item())
    sgn = lambda d: torch.where(d > half_bin, 1, torch.where(d < -half_bin, -1, 0))
    dirs.append((sgn(dt) == sgn(dq)).float().mean().item())
    oerr.append(((q - q.mean()) - (t - t.mean())).abs().mean().item())


def word_cents(tc, b, R):
    """token codes -> one level (cents, nan unvoiced) per word segment"""
    out, prev = [], None
    for x in tc:
        if x == 0:
            prev = None
            continue
        if prev is None:
            out.append(np.nan if x == 1 else (x - FIRST) * b - R)
        prev = x
    return np.array(out, np.float64)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('ckpts', nargs='+')
    ap.add_argument('--temperature', type=float, default=0.0)
    ap.add_argument('--teacher', action='store_true', help='also score the teacher a090 renders against a100')
    ap.add_argument('--device', default='cuda')
    args = ap.parse_args()
    dev = torch.device(args.device)
    cfg0 = torch.load(Path(args.ckpts[0]).expanduser(), map_location='cpu', weights_only=False)['config']
    cb = pickle.load(open(Path(cfg0['codes']).expanduser(), 'rb'))
    assert cb.get('mode') == 'level', 'cents only make sense for level codes'
    codes, b, R = cb['token_codes'], cb['bin'], cb['range']
    c1, phon, _, sproj = load_stage1(cfg0['stage1'])
    phon, sproj = phon.to(dev).eval(), sproj.to(dev).eval()
    w = Path(cfg0['work'])
    val = load_split(w / 'render', [w / 'manifests/presets_eval.jsonl'], Path(c1['out']) / 'keep_all.txt', 24000, 256)
    cs = None
    cfgs = [torch.load(Path(c).expanduser(), map_location='cpu', weights_only=False)['config'] for c in args.ckpts]
    if any(c.get('pred_style') for c in cfgs):
        from tools.student.train_swapd import utterance_styles
        trn = load_split(w / 'render', [w / 'manifests/presets_train.jsonl'], Path(c1['out']) / 'keep_all.txt', 24000, 256)
        ps = utterance_styles(trn, val, 'pred', phon, sproj, dev, w)
        mu = np.mean(list(ps.values()), 0)
        F_ps = segment_features(val, phon, sproj, dev, clip_style={u: (v - mu) * 5 for u, v in ps.items()})
    if any(c.get('clip_style') for c in cfgs):
        allv = load_split(w / 'render', [w / 'manifests/presets_train.jsonl', w / 'manifests/presets_eval.jsonl'],
                          Path(c1['out']) / 'keep_all.txt', 24000, 256)
        cs = {it.utt: np.r_[packed.load(w / 'render' / 'feat' / f'{it.utt}.npz')['style_ref'],
                            packed.load(w / 'render' / 'feat' / f'{it.utt}.npz')['style_s']].astype(np.float32) for it in allv}
        mu = np.mean(list(cs.values()), 0)
        cs = {u: (v - mu) * 5 for u, v in cs.items()}
    F_ = segment_features(val, phon, sproj, dev)
    F_ext = {k: segment_features(val, phon, sproj, dev, ext=k) for k in {(c['ext_feats'], c['ext_key']) for c in cfgs if c.get('ext_feats')}}
    F_cs = segment_features(val, phon, sproj, dev, clip_style=cs) if cs is not None else None
    us = [it.utt for it in val]
    cents = lambda c: (c - FIRST).float() * b - R
    for path in args.ckpts:
        ck = torch.load(Path(path).expanduser(), map_location=dev, weights_only=False)
        cfg = ck['config']
        m = ProsodyLM(cfg['in_dim'], cfg['n_codes'], cfg['d'], cfg['layers'], cfg['hidden'], ar=not cfg['no_ar'],
                      prefill=not cfg.get('no_prefill', False), arch=cfg.get('arch', 'rwkv'),
                      delivery_dim=cfg.get('delivery_dim', 0), n_peak=cfg.get('n_peak', 0),
                      n_dcodes=cfg.get('n_dcodes', 0), dcode_hier=cfg.get('dcode_hier')).to(dev).eval()
        m.load_state_dict(ck['model'])
        crf = None
        if ck.get('crf'):
            crf = WordCRF(cfg['n_codes']).to(dev); crf.load_state_dict(ck['crf'])
        err, same, near, sp, corr, dirs, oerr = [], [], [], [], [], [], []
        g = torch.Generator(device=dev).manual_seed(0)
        with torch.no_grad():
            for i in range(0, len(us), 64):
                x, y, lens = make_batch(us[i:i + 64], F_ps if cfg.get('pred_style') else F_cs if cfg.get('clip_style') else
                                     F_ext[(cfg['ext_feats'], cfg['ext_key'])] if cfg.get('ext_feats') else F_, codes, dev)
                if crf is not None:          # joint Viterbi over the words
                    lo = m(x, torch.full_like(y, cfg['n_codes']).clamp(min=0), lens)
                    E, _, wm, idx = crf.words(lo, y)
                    pv = crf.viterbi(E, wm)
                    p = torch.zeros_like(y)
                    for i_, ix in enumerate(idx):
                        p[i_, ix] = pv[i_, :len(ix)]
                else:
                    p = m.decode(x, args.temperature, g, lens)
                for j in range(len(lens)):
                    ok = (y[j] >= FIRST) & (p[j] >= FIRST)
                    if ok.sum() < 3:
                        continue
                    t, q = cents(y[j][ok]), cents(p[j][ok])
                    err.append((q - t).abs()); same.append(q == t); near.append((q - t).abs() <= b)
                    
                    pattern(t, q, sp, corr, dirs, oerr)
        err, same, near = torch.cat(err), torch.cat(same).float(), torch.cat(near).float()
        print(f"{Path(path).parent.name}/{Path(path).name} (epoch {ck['epoch']}): word level |err| mean {err.mean():.0f} c, "
              f"median {err.median():.0f} c, same bin {same.mean():.2f}, within 1 bin {near.mean():.2f}, "
              f"| pattern: corr {np.mean(corr):.2f}, move direction {np.mean(dirs):.2f}, offset-removed err {np.mean(oerr):.0f} c, "
              f"move spread {np.mean(sp):.2f}", flush=True)
    if args.teacher:
        sp, corr, dirs, oerr, err = [], [], [], [], []
        pool = [u for u in codes if '_a100_' in u][:4000]        # val lines are all 1.0x: use training lines
        for u in pool:
            if u.replace('_a100_', '_a090_') not in codes:
                continue
            t, q = word_cents(codes[u], b, R), word_cents(codes[u.replace('_a100_', '_a090_')], b, R)
            if len(t) != len(q):
                continue
            ok = ~np.isnan(t) & ~np.isnan(q)
            if ok.sum() < 3:
                continue
            t, q = torch.tensor(t[ok]), torch.tensor(q[ok])
            err.append((q - t).abs()); pattern(t, q, sp, corr, dirs, oerr)
        print(f"teacher a090 vs a100 ({len(corr)} lines): word level |err| mean {torch.cat(err).mean():.0f} c "
              f"| pattern: corr {np.mean(corr):.2f}, move direction {np.mean(dirs):.2f}, offset-removed err {np.mean(oerr):.0f} c, "
              f"move spread {np.mean(sp):.2f}", flush=True)


if __name__ == '__main__':
    main()
