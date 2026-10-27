"""The teacher's decoder rendering the student's own prosody (durations, F0, voicing, energy): the relabel tool of
docs/ARCHITECTURE-student.md 5.6/5.7 (targets for a decoder fine-tune on its runtime inputs), and a diagnostic: if a
student artifact survives the teacher's decoder, it is in the contour, not in our decoder.

The student front end (a level-coded F0Net + melody model, full_student.Melody) runs as at runtime; its
durations (teacher frames of 600 samples) go to StyleTTS2 as-is, and its log-F0 / voicing / standardized energy are
resampled from student frames (hop 256) to the teacher's F0 rate (hop 300), F0 = 0 where unvoiced, energy back in the
teacher's units. StyleTTS2Teacher.synthesize(override=...) then skips its own duration and F0/energy predictions.

    python -m tools.student.teacher_render --utts <ids> --stage1 <coded F0Net> --lm <prosody_lm> --out <dir>
"""
import argparse
import json
from pathlib import Path

import numpy as np
import torch
from scipy.io import wavfile

import tools.student.data as sdata
from tools.student.data import TEACHER_F0_HOP, TEACHER_SR, student_frames
from tools.student import packed


def student_prosody(phon, f0net, sproj, melody, tokens, style, stats, device, vthr=0.0):
    """-> dur (teacher frames per token), f0 Hz and energy (teacher units) at the teacher's F0 rate"""
    from tools.student.model import POS_CH, position_channels, style_channels
    tok = torch.as_tensor(tokens, dtype=torch.long, device=device)[None]
    st = torch.as_tensor(style, device=device)[None]
    s_phon, s_frame = sproj(st)
    films = sproj.films(st)
    feats, log_dur = phon(tok, torch.tensor([len(tokens)], device=device), s_phon, films.get('dur'))
    dur = torch.round(torch.exp(log_dur[0])).clamp(min=1).long().cpu().numpy()
    frames = student_frames(dur, 24000, 256)
    fr = torch.as_tensor(frames, device=device)
    x = torch.repeat_interleave(feats[0], fr, dim=-1)[None]
    T = x.shape[-1]
    x = torch.cat([x, style_channels(s_frame, T), position_channels(tok, fr[None], T),
                   melody(tokens, frames, feats[0], s_frame[0])], 1)
    raw = f0net(x, films.get('f0'))[0].float().cpu().numpy()
    L = 2 * int(dur.sum())
    src = (np.arange(T) + 0.5) * 256 / 24000
    dst = (np.arange(L) + 0.5) * TEACHER_F0_HOP / TEACHER_SR
    v = np.interp(dst, src, (raw[1] > vthr).astype(np.float64)) > 0.5
    f0 = np.where(v, np.exp(np.interp(dst, src, raw[0])), 0.0)
    en = np.interp(dst, src, raw[2]) * stats['e_std'] + stats['e_mean']
    return dur, f0.astype(np.float32), en.astype(np.float32)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--utts', required=True)
    ap.add_argument('--stage1', required=True, help='level-coded F0Net (train_swapd --codes)')
    ap.add_argument('--lm', required=True, help='prosody_lm checkpoint')
    ap.add_argument('--out', required=True)
    ap.add_argument('--manifest', default='corpus_work/manifests/presets_eval.jsonl')
    ap.add_argument('--render', default='corpus_work/render')
    ap.add_argument('--repo', default='../StyleTTS2')
    ap.add_argument('--config', default='Models/GLaDOS/config.yml')
    ap.add_argument('--checkpoint', default='Models/GLaDOS/epoch_2nd_00079.pth')
    ap.add_argument('--vthr', type=float, default=0.0)
    ap.add_argument('--device', default='cuda')
    args = ap.parse_args()
    from tools.corpus.styletts2_teacher import StyleTTS2Teacher
    from tools.student.eval_f0_words import load as load_coded
    from tools.student.full_student import Melody
    dev = torch.device(args.device)
    phon, f0net, sproj, cb, code_dim = load_coded(args.stage1, dev)        # sets the preset centroids
    stats = torch.load(Path(args.stage1).expanduser(), map_location='cpu', weights_only=False)['config']['stats']
    melody = Melody(args.lm, cb, dev)
    teacher = StyleTTS2Teacher(repo=args.repo, config=args.config, checkpoint=args.checkpoint, device=args.device)
    teacher.alpha = 0.0                                                     # timbre = the preset's, as rendered
    rows = {json.loads(l)['utt']: json.loads(l) for l in open(args.manifest, encoding='utf-8')}
    out = Path(args.out).expanduser(); out.mkdir(parents=True, exist_ok=True)
    with torch.no_grad():
        for u in args.utts.split(','):
            r = rows[u]
            z = packed.load(Path(args.render) / 'feat' / f'{u}.npz')
            style = sdata.CENTROIDS[r['style']]
            dur, f0, en = student_prosody(phon, f0net, sproj, melody, z['tokens'].astype(np.int64), style, stats, dev, args.vthr)
            ref_s = torch.as_tensor(style, device=dev)[None]
            y = teacher.synthesize(r['text'], r['phonemes'], ref_s=ref_s, override={'dur': dur, 'f0': f0, 'energy': en})
            wavfile.write(out / f'{u}.wav', TEACHER_SR, (np.clip(y, -1, 1) * 32767).astype(np.int16))
            print(f'{u}: {len(y) / TEACHER_SR:.2f} s', flush=True)


if __name__ == '__main__':
    main()
