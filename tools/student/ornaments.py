"""Grace notes: how often the teacher ornaments a word, and whether the level-conditioned F0Net reproduces it.

The user (2026-10-23) hears GLaDOS's "grace note" slides ("Good *news*", "Lindsey *road*") missing from every student.
On those words the teacher holds an upper note 300-500 c above the target for 60-100 ms, snaps down in ~30 ms and
holds the target flat; the student draws a ~150 ms ramp between the two. A level code (one 50 c bin per word) can't
carry a second note, so F0Net has to guess it, and a regressor averaging snaps at varying times draws a ramp.

Fit per word (voiced frames, one edge frame dropped each side, cents): hold A for s frames, a linear transition of L
frames, hold B; least squares over (s, L). Labels:
  flat    |B - A| < JUMP
  grace   transition <= SNAP frames, first hold short (<= GRACE_MAX frames and shorter than the second): an ornament
          note before the word's main note (grace_down = upper grace note, the GLaDOS one; grace_up = from below)
  snap    a fast transition later in the word (the main note first, then a drop/jump away)
  glide   a slower transition (> SNAP frames) that still fits two holds well
  other   none of the above fits (rms > FIT_RMS)
Scores the teacher's contour and F0Net's own output (teacher durations and voicing) on the held-out lines.

    python -m tools.student.ornaments ~/hdd/machine-learning/tts/student/stage3_level_oracle/epoch_04.pt
    python -m tools.student.ornaments <coded F0Net> --lm <prosody_lm best.pt>    # codes from the melody model instead
"""
import argparse
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import torch

from tools.student.eval_f0_words import load, predict
from tools.student.data import load_split
from tools.student.notes import C2
from tools.student.prosody_codes import segments

MIN_FRAMES, JUMP, SNAP, GRACE_MAX, FIT_RMS, MAX_L = 9, 150.0, 3, 15, 40.0, 12
KINDS = ['flat', 'grace_down', 'grace_up', 'snap_down', 'snap_up', 'glide_down', 'glide_up', 'other']


def fit(c):
    """c: [n] cents -> (A, B, s, L, rms) of the best hold-transition-hold fit"""
    n = len(c)
    i = np.arange(n)[None, None, :] + 0.5
    s = np.arange(n)[:, None, None]
    L = np.arange(MAX_L + 1)[None, :, None]
    t = np.clip((i - s) / np.maximum(L, 1), 0, 1)
    t = np.where(L == 0, (i > s).astype(float), t)                      # [s, L, n]
    ok = (s[:, :, 0] >= 2) & (n - s[:, :, 0] - L[:, :, 0] >= 2)
    tm, cm = t.mean(-1, keepdims=True), c.mean()
    var = ((t - tm) ** 2).sum(-1)
    k = ((t - tm) * (c - cm)).sum(-1) / np.maximum(var, 1e-9)          # B - A
    a = cm - k * tm[..., 0]                                            # A
    sse = (((a[..., None] + k[..., None] * t) - c) ** 2).sum(-1)
    sse = np.where(ok & (var > 1e-6), sse, np.inf)
    si, li = np.unravel_index(np.argmin(sse), sse.shape)
    return a[si, li], a[si, li] + k[si, li], int(si), int(li), float(np.sqrt(sse[si, li] / n))


def label(c):
    A, B, s, L, rms = fit(c)
    j = B - A
    d = 'down' if j < 0 else 'up'
    if abs(j) < JUMP:
        kind = 'flat'
    elif rms > FIT_RMS:
        kind = 'other'
    elif L <= SNAP:
        kind = ('grace_' if s <= GRACE_MAX and s < len(c) - s - L else 'snap_') + d
    else:
        kind = 'glide_' + d
    return kind, dict(A=A, B=B, jump=j, s=s, L=L, rms=rms)


def overshoot(c):
    """the GLaDOS figure: an upper note early in the word, above the note it settles on. -> (up, fall, rise): cents
    from the settled level (median of the second half) up to the peak in the first 60%, frames from the peak down to
    within 20% of that height of the level, and cents the voice climbed into the peak from the word's start"""
    n = len(c)
    lvl = np.median(c[n // 2:])
    p = int(np.argmax(c[:max(3, int(0.6 * n))]))
    up = c[p] - lvl
    below = np.flatnonzero(c[p:] < lvl + 0.2 * up)
    return up, (int(below[0]) if len(below) else n - p), c[p] - c[0]


def words(it, lf):
    """-> [(word index, is line-final-before-punctuation, kind, fit)] for words with enough voiced frames"""
    segs = segments(it.tokens)
    edges = np.r_[0, np.cumsum(it.frames)]
    v = it.voiced > 0
    out = []
    for k, (a, b, w) in enumerate(segs):
        if not w:
            continue
        idx = np.arange(edges[a], edges[b])[v[edges[a]:edges[b]]][1:-1]
        if len(idx) < MIN_FRAMES:
            continue
        final = not _is_space(it.tokens, segs, k + 1)
        kind, f = label(lf[idx] * C2)
        f['up'], f['fall'], f['rise'] = overshoot(lf[idx] * C2)
        out.append((k, final, kind, f))
    return out


def _is_space(tokens, segs, k):
    """a word followed by a plain space vs punctuation: the next separator run has a non-space token"""
    from tools.student.model import SPACE_TOKEN
    while k < len(segs) and not segs[k][2]:
        if tokens[segs[k][0]] != SPACE_TOKEN:
            return False
        k += 1
    return True


@torch.no_grad()
def predict_lm(it, phon, f0, sp, melody, device):
    """eval_f0_words.predict with the code channels from the melody model (full_student.Melody)"""
    from tools.student.model import position_channels, style_channels
    tok = torch.from_numpy(it.tokens).long()[None].to(device)
    st = torch.from_numpy(it.style)[None].to(device)
    s_phon, s_frame = sp(st); films = sp.films(st)
    feats, _ = phon(tok, torch.tensor([tok.shape[1]]), s_phon, films.get('dur'))
    fr = torch.from_numpy(it.frames).to(device)
    x = torch.repeat_interleave(feats[0], fr, dim=-1)[None]
    T = x.shape[-1]
    x = torch.cat([x, style_channels(s_frame, T), position_channels(tok, fr[None], T),
                   melody(it.tokens, it.frames, feats[0], s_frame[0])], 1)
    return f0(x, films.get('f0'))[0, 0].float().cpu().numpy()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('ckpt')
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--lm', help="prosody_lm checkpoint: F0Net's codes from the melody model (teacher durations), not the teacher")
    ap.add_argument('--show', nargs='*', default=['01fd86839066_a100_p0', '39e41fbee359_a100_p2'])
    args = ap.parse_args()
    dev = torch.device('cpu')
    torch.set_num_threads(8)
    phon, f0, sp, cb, code_dim = load(args.ckpt, dev)
    melody = None
    if args.lm:
        from tools.student.full_student import Melody
        melody = Melody(args.lm, cb, dev)
    w = Path(args.work)
    val = load_split(w / 'render', [w / 'manifests/presets_eval.jsonl'],
                     Path('~/hdd/machine-learning/tts/student/stage1_presets_pos/keep_all.txt').expanduser(), 24000, 256)
    T, P, by_final = [], [], []
    by = defaultdict(Counter)
    for it in val:
        lf_p = predict(it, phon, f0, sp, cb, code_dim, dev) if melody is None else predict_lm(it, phon, f0, sp, melody, dev)
        wt, wp = words(it, it.log_f0), words(it, lf_p)
        pre = int(it.utt.rsplit('_p', 1)[1])
        for (k, final, kt, ft), (_, _, kp, fp) in zip(wt, wp):
            T.append((kt, ft)); P.append((kp, fp)); by_final.append(final)
            by[f'preset {pre}'][kt] += 1
            by['line/phrase-final' if final else 'mid-phrase'][kt] += 1
        if it.utt in args.show:
            print(f'\n{it.utt}: word: teacher kind (A->B, s, L) | F0Net kind')
            for (k, _, kt, ft), (_, _, kp, fp) in zip(wt, wp):
                print(f'  word {k:2d}: up {ft["up"]:+4.0f}/{fp["up"]:+4.0f} c, {kt:10s} ({ft["A"]:+5.0f}->{ft["B"]:+5.0f} c, hold {ft["s"]:2d}, trans {ft["L"]:2d} fr, rms {ft["rms"]:3.0f})'
                      f' | {kp:10s} ({fp["A"]:+5.0f}->{fp["B"]:+5.0f}, hold {fp["s"]:2d}, trans {fp["L"]:2d})')
    n = len(T)
    print(f'\n{len(val)} lines, {n} words with >= {MIN_FRAMES} voiced frames (frame 10.7 ms)')
    ct, cp = Counter(k for k, _ in T), Counter(k for k, _ in P)
    print('kind          teacher   F0Net')
    for k in KINDS:
        print(f'{k:12s} {ct[k] / n:7.1%} {cp[k] / n:7.1%}')
    print('\nteacher kind by context:')
    for g in sorted(by):
        c = by[g]; m = sum(c.values())
        print(f'  {g:20s} n={m:5d} ' + ' '.join(f'{k} {c[k] / m:.1%}' for k in KINDS[1:7]))
    print('\nconfusion (rows teacher, cols F0Net, row %):')
    print(' ' * 12 + ''.join(f'{k[:10]:>11s}' for k in KINDS))
    for kt in KINDS:
        row = [kp for (a, _), (kp, _) in zip(T, P) if a == kt]
        if row:
            c = Counter(row)
            print(f'{kt:12s}' + ''.join(f'{c[k] / len(row):11.0%}' for k in KINDS))
    g = [(ft, fp) for (kt, ft), (_, fp) in zip(T, P) if kt == 'grace_down']
    if g:
        ft, fp = zip(*g)
        print(f'\nteacher upper grace notes (n={len(g)}): teacher jump {np.median([f["jump"] for f in ft]):+.0f} c, '
              f'grace hold {np.median([f["s"] for f in ft]) * 10.7:.0f} ms, transition {np.median([f["L"] for f in ft]) * 10.7:.0f} ms | '
              f'F0Net on the same words: jump {np.median([f["jump"] for f in fp]):+.0f} c, '
              f'hold {np.median([f["s"] for f in fp]) * 10.7:.0f} ms, transition {np.median([f["L"] for f in fp]) * 10.7:.0f} ms')

    print('\nupper-note overshoot (peak in the first 60% of the word above its settled level):')
    up_t = np.array([f['up'] for _, f in T]); up_p = np.array([f['up'] for _, f in P])
    fall_t = np.array([f['fall'] for _, f in T]); fall_p = np.array([f['fall'] for _, f in P])
    for th in (100, 150, 250, 400):
        print(f'  >= {th:3d} c: teacher {np.mean(up_t >= th):5.1%}  F0Net {np.mean(up_p >= th):5.1%}')
    big = up_t >= 250
    print(f'  on the teacher words with >= 250 c (n={big.sum()}): teacher overshoot {np.median(up_t[big]):.0f} c, fall '
          f'{np.median(fall_t[big]) * 10.7:.0f} ms, climb into it {np.median([f["rise"] for (_, f), b in zip(T, big) if b]):.0f} c | '
          f'F0Net {np.median(up_p[big]):.0f} c, fall {np.median(fall_p[big]) * 10.7:.0f} ms, F0Net >= 250 c on {np.mean(up_p[big] >= 250):.0%} of them')
    fin = np.array([f for f in by_final])
    hit = fin & (up_t >= 400)
    calm = fin & (up_t < 150)
    print(f'  same words? phrase-final teacher >= 400 c (n={hit.sum()}): F0Net >= 250 c on {np.mean(up_p[hit] >= 250):.0%}, >= 400 c on '
          f'{np.mean(up_p[hit] >= 400):.0%} | phrase-final teacher < 150 c (n={calm.sum()}): F0Net >= 400 c on {np.mean(up_p[calm] >= 400):.0%} (false alarms)')
    for name, m in (('phrase-final', fin), ('mid-phrase', ~fin)):
        print(f'  {name:12s} words (n={m.sum()}): median overshoot teacher {np.median(up_t[m]):.0f} c / F0Net {np.median(up_p[m]):.0f} c; '
              f'>= 250 c teacher {np.mean(up_t[m] >= 250):.0%} / F0Net {np.mean(up_p[m] >= 250):.0%}; '
              f'>= 400 c teacher {np.mean(up_t[m] >= 400):.0%} / F0Net {np.mean(up_p[m] >= 400):.0%}')


if __name__ == '__main__':
    main()
