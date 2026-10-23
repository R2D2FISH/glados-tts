"""Hear the whole student: stage-1 PhonemeNet durations and F0Net prosody voiced by a stage-2 decoder,
with nothing from the teacher (what the device runs; stage 2's own samples use teacher durations/F0).

    python -m tools.student.full_student ~/hdd/machine-learning/tts/student/stage2_384x16/latest.pt \
        --utts 163971ba8785_a100_p2,060f0ebf64a2_a100_p1

The stage-1 checkpoint is the one the decoder was trained with (its config's --stage1). F0Net's output
goes through decoder_f0e (hard voicing, interpolated pitch, +45 cents) into the decoder, as at runtime. Writes <decoder dir>/samples/full_student/<utt>.wav
(24 kHz) and index.tsv (utt, preset, text).
"""
import argparse
import json
from pathlib import Path

import numpy as np
import torch
from scipy.io import wavfile

from tools.student import data as sdata
from tools.student.data import student_frames
from tools.student.k210_f0net import load as load_stage1
from tools.student.model import POS_CH, DecoderNet, SpectralHead, decoder_f0e, position_channels, smooth_f0, style_channels
from tools.student.notes import TapHead, apply_taps, fuzzy_kf, interp_np, note_smooth
from tools.student.prosody_codes import segments
from tools.student.train_decoder import synth


def word_stretch(f0e, raw, tokens, frames, k):
    """Move each word's log-F0 so its level (median over its voiced frames) sits k times further from the sentence's
    mean word level; shapes inside words are kept. The L1-trained F0Net hedges the sentence pattern (word-level moves
    0.77 of the teacher's, correlation 0.86); x1.3 restores full-size moves at the same correlation
    (eval_f0_words --stretch). A deterministic CPU post-process."""
    f0e = f0e.clone()
    lf = f0e[0, 0]
    v = (raw[0, 1] > 0).cpu().numpy()
    e = np.r_[0, np.cumsum(frames)]
    words = []
    for a, b, word in segments(np.asarray(tokens)):
        s, t = e[a], e[b]
        if word and v[s:t].sum() >= 3:
            words.append((s, t, float(lf[s:t][torch.from_numpy(v[s:t]).to(lf.device)].median())))
    if len(words) < 2:
        return f0e
    m = np.mean([w[2] for w in words])
    for s, t, lv in words:
        lf[s:t] += (k - 1) * (lv - m)
    return f0e


@torch.no_grad()
def full_student(phon, f0net, sproj, dec, head, tokens, style, sr, hop, device, prep=True, cents=45.0, taps=None, pitch='hann',
                 stretch=1.0):
    """tokens (int ids), style (preset centre) -> waveform float [-1, 1], and the predicted durations"""
    tok = torch.as_tensor(tokens, dtype=torch.long, device=device)[None]
    st = torch.as_tensor(style, device=device)[None]
    s_phon, s_frame = sproj(st)
    films = sproj.films(st)
    feats, log_dur = phon(tok, torch.tensor([len(tokens)], device=device), s_phon, films.get('dur'))
    dur = torch.round(torch.exp(log_dur[0])).clamp(min=1).long().cpu().numpy()
    frames = torch.as_tensor(student_frames(dur, sr, hop), device=device)
    aligned = torch.repeat_interleave(feats[0], frames, dim=-1)[None]          # the decoder's input
    f0_in = torch.cat([aligned, style_channels(s_frame, aligned.shape[-1])], 1)
    if f0net.inp.in_channels == f0_in.shape[1] + POS_CH:
        f0_in = torch.cat([f0_in, position_channels(tok, frames[None], f0_in.shape[-1])], 1)
    raw, h = f0net(f0_in, films.get('f0'), hidden=True)
    f0e = decoder_f0e(raw, cents) if prep else smooth_f0(raw)
    if taps is not None or pitch in ('adaptive', 'fkf'):      # replace the Hann on log-F0 (notes.py)
        r = raw[0].float().cpu().numpy()
        lf = torch.from_numpy(interp_np(r[0], r[1]) + cents * np.log(2) / 1200).float().to(device)[None]
        f0e = f0e.clone()
        if taps is not None:
            f0e[0, 0] = apply_taps(lf, taps(h))[0]
        else:
            f0e[0, 0] = torch.from_numpy((note_smooth if pitch == 'adaptive' else fuzzy_kf)(lf[0].cpu().numpy())).to(device)
    if stretch != 1.0:
        f0e = word_stretch(f0e, raw, tokens, frames.cpu().numpy(), stretch)
    T = aligned.shape[-1]
    y = synth(dec, head, aligned, f0e, hop, (T - 1) * hop)[0]
    return y.clamp(-1, 1).cpu().numpy(), dur


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('decoder', help='stage-2 latest.pt')
    ap.add_argument('--manifest', default='corpus_work/manifests/presets_eval.jsonl')
    ap.add_argument('--render', default='corpus_work/render')
    ap.add_argument('--utts', help='comma-separated utt ids (default: the first --n of the manifest)')
    ap.add_argument('--n', type=int, default=6)
    ap.add_argument('--out')
    ap.add_argument('--device', default='cuda')
    ap.add_argument('--stage1', help="stage-1-format checkpoint (default: the decoder config's)")
    ap.add_argument('--pitch', choices=['hann', 'adaptive', 'fkf'], default='hann', help='log-F0 smoothing without learned taps')
    ap.add_argument('--stretch', type=float, default=1.0, help='word-level stretch around the sentence mean (word_stretch)')
    ap.add_argument('--raw', action='store_true', help='F0Net straight into smooth_f0 (before decoder_f0e)')
    ap.add_argument('--cents', type=float, default=45.0, help='pitch offset (decoder_f0e): the 384x16 decoder renders ~30-45 cents flat')
    args = ap.parse_args()
    device = torch.device(args.device)
    ck = torch.load(Path(args.decoder).expanduser(), map_location='cpu', weights_only=False)
    cfg = ck['config']
    _, phon, f0net, sproj = load_stage1(args.stage1 or cfg['stage1'])                       # sets the preset centroids
    phon, f0net, sproj = phon.to(device), f0net.to(device), sproj.to(device)
    s1 = torch.load(Path(args.stage1 or cfg['stage1']).expanduser(), map_location='cpu', weights_only=False)
    taps = None
    if s1.get('taps'):
        taps = TapHead(f0net.inp.out_channels, s1['taps']['proj.bias'].shape[0]).to(device).eval()
        taps.load_state_dict(s1['taps'])
        print('learned taps:', taps.k)
    dec = DecoderNet(ch=cfg['ch'], blocks=cfg['blocks']).to(device)
    head = SpectralHead(ch=cfg['ch']).to(device)
    dec.load_state_dict(ck['dec']); head.load_state_dict(ck['head'])
    dec.eval(); head.eval()
    out = Path(args.out).expanduser() if args.out else Path(args.decoder).expanduser().parent / 'samples' / 'full_student'
    out.mkdir(parents=True, exist_ok=True)
    rows = {json.loads(l)['utt']: json.loads(l) for l in open(args.manifest, encoding='utf-8')}
    utts = args.utts.split(',') if args.utts else list(rows)[:args.n]
    index = []
    for u in utts:
        r = rows[u]
        z = np.load(Path(args.render) / 'feat' / f'{u}.npz')
        y, dur = full_student(phon, f0net, sproj, dec, head, z['tokens'].astype(np.int64), sdata.CENTROIDS[r['style']],
                              cfg['sr'], cfg['hop'], device, not args.raw, args.cents, taps, args.pitch,
                              args.stretch)
        wavfile.write(out / f'{u}.wav', cfg['sr'], (y * 32767).astype(np.int16))
        index.append(f"{u}\t{r['preset']}\t{r['text']}")
        print(f'{u}: {len(y) / cfg["sr"]:.2f} s ({int(dur.sum())} teacher duration frames)', flush=True)
    (out / 'index.tsv').write_text('\n'.join(index) + '\n', encoding='utf-8')
    print(f'{len(utts)} lines -> {out}')


if __name__ == '__main__':
    main()
