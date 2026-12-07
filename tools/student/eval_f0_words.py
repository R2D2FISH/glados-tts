"""Word-level scores of F0Net's pitch on the held-out lines (teacher durations): the sentence pattern of word levels
and the shape inside each word, from F0Net's own output, vs the teacher's. Phoneme-to-phoneme moves
(train_swapd.token_moves) are dominated by phoneme-scale detail that word codes don't carry: even each word's exact
8-point teacher contour scores worse there than F0Net (110 vs 79 cents), so code-conditioned F0Nets are judged here.

Per line: word levels = median inner voiced log-F0 per word (prosody_codes.word_levels' definition), shapes = the
word's 8-point level-removed contour (prosody_codes.descriptors). Reports per-sentence correlation of word levels,
direction agreement of word-to-word moves (25-cent dead band), offset-removed level error, word-move spread, and
shape error (rms over the 8 points, level removed) plus slope-sign agreement on words with a clear slope.

    python -m tools.student.eval_f0_words work/student/stage1_presets_pos/best.pt work/student/stage3_level_oracle/epoch_04.pt
"""
import argparse
import copy
import pickle
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

from tools.student.data import load_split, use_preset_centroids
from tools.student.model import POS_CH, STYLE_CH, F0Net, PhonemeNet, StyleProj, position_channels, style_channels
from tools.student.notes import C2
from tools.student.prosody_codes import FIRST, descriptors
from tools.student.train_swapd import CODE_GAIN, frame_codes
from tools.paths import DATA


def load(path, device):
    ck = torch.load(Path(path).expanduser(), map_location='cpu', weights_only=False)
    c = ck['config']
    use_preset_centroids(c['preset_centroids'])
    code_dim = c.get('code_dim', 0)
    phon = PhonemeNet(noise_dim=c.get('noise', 0))
    f0 = F0Net(block=c['block'], style_ch=STYLE_CH, pos_ch=(POS_CH if c.get('pos') else 0) + code_dim)
    film = dict(film_f0=(len(f0.blocks), f0.inp.out_channels), film_dur=(len(phon.dur), phon.dur_in.out_channels)) if c.get('film') else {}
    sp = StyleProj(**film)
    if any('fq' in k for k in ck['f0']):        # train_swapd --qat
        from tools.student.model import enable_qat_f0
        enable_qat_f0(f0)
    phon.load_state_dict(ck['phoneme']); f0.load_state_dict(ck['f0']); sp.load_state_dict(ck['style_proj'])
    cb = pickle.load(open(Path(c['codes']).expanduser(), 'rb')) if c.get('codes') else None
    return [m.to(device).eval() for m in (phon, f0, sp)] + [cb, code_dim]


@torch.no_grad()
def predict(it, phon, f0, sp, cb, code_dim, device):
    tok = torch.from_numpy(it.tokens).long()[None].to(device)
    st = torch.from_numpy(it.style)[None].to(device)
    s_phon, s_frame = sp(st); films = sp.films(st)
    feats, _ = phon(tok, torch.tensor([tok.shape[1]]), s_phon, films.get('dur'))
    fr = torch.from_numpy(it.frames).to(device)
    x = torch.repeat_interleave(feats[0], fr, dim=-1)[None]
    T = x.shape[-1]
    x = torch.cat([x, style_channels(s_frame, T), position_channels(tok, fr[None], T)], 1)
    if code_dim:
        c = frame_codes([it], cb['token_codes'], T).to(device)
        word = (c >= FIRST).float()
        ch = [((c - FIRST).float() * cb['bin'] - cb['range']) / 600 * word, word, (c == 0).float()]
        ch = torch.stack(ch, 1)
        if cb.get('mode') == 'level_shape':
            s = frame_codes([it], cb['token_shapes'], T, -1).to(device)
            oh = F.one_hot(s.clamp(min=0), cb['n_shapes']).float() * (s >= 0).float()[..., None]
            ch = torch.cat([ch, oh.transpose(1, 2)], 1)
        x = torch.cat([x, CODE_GAIN * ch], 1)
    return f0(x, films.get('f0'))[0, 0].float().cpu().numpy()


def word_stats(it, lf):
    """per word: level (cents, absolute log-F0 * C2) and 8-pt level-removed shape, from contour lf"""
    it2 = copy.copy(it); it2.log_f0 = np.where(it.voiced > 0, lf, 0).astype(np.float32)
    segs, desc = descriptors(it2)       # cents vs the line's median
    v = it.voiced > 0
    med = np.median(lf[v]) * C2 if v.any() else 0
    lv = np.array([np.median(d) + med if not np.isnan(d[0]) else np.nan for d in desc])
    shp = np.array([d - np.median(d) if not np.isnan(d[0]) else np.full(8, np.nan) for d in desc])
    return lv, shp


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('ckpts', nargs='+')
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--stretch', type=float, nargs='*', default=[1.0],
                    help='also score word levels stretched around each sentence mean (the bar a melody model must beat)')
    ap.add_argument('--device', default='cpu')
    args = ap.parse_args()
    dev = torch.device(args.device)
    w = Path(args.work)
    val = None
    for path in args.ckpts:
        phon, f0, sp, cb, code_dim = load(path, dev)
        if val is None:
            val = load_split(w / 'render', [w / 'manifests/presets_eval.jsonl'],
                             DATA / 'student/stage1_presets_pos/keep_all.txt', 24000, 256)
            teacher = {it.utt: word_stats(it, it.log_f0) for it in val}
        preds = {it.utt: word_stats(it, predict(it, phon, f0, sp, cb, code_dim, dev)) for it in val}
        for k in args.stretch:
            corr, dirs, oerr, spread, serr, ssign = [], [], [], [], [], []
            for it in val:
                lv, shp = preds[it.utt]
                m_ = np.nanmean(lv)
                lv = m_ + k * (lv - m_)
                tl, ts = teacher[it.utt]
                ok = ~np.isnan(lv) & ~np.isnan(tl)
                if ok.sum() < 3:
                    continue
                a, b = tl[ok], lv[ok]
                if a.std() > 0 and b.std() > 0:
                    corr.append(np.corrcoef(a, b)[0, 1])
                da, db = np.diff(a), np.diff(b)
                sg = lambda d: np.where(d > 25, 1, np.where(d < -25, -1, 0))
                dirs.append(np.mean(sg(da) == sg(db)))
                oerr.append(np.mean(np.abs((b - b.mean()) - (a - a.mean()))))
                spread.append(db.std() / max(da.std(), 1))
                serr += list(np.sqrt(np.mean((shp[ok] - ts[ok]) ** 2, 1)))
                slope_t, slope_p = ts[ok][:, -1] - ts[ok][:, 0], shp[ok][:, -1] - shp[ok][:, 0]
                clear = np.abs(slope_t) > 100
                ssign += list(np.sign(slope_t[clear]) == np.sign(slope_p[clear]))
            name = f'{Path(path).parent.name}/{Path(path).name}' + (f' x{k:g}' if k != 1 else '')
            print(f'{name}: word levels corr {np.mean(corr):.2f}, direction {np.mean(dirs):.2f}, offset-removed {np.mean(oerr):.0f} c, '
                  f'move spread {np.mean(spread):.2f} | word shapes rms {np.mean(serr):.0f} c, slope sign {np.mean(ssign):.2f}', flush=True)


if __name__ == '__main__':
    main()
