"""Relabel the corpus with the student's own prosody and the teacher's audio for it (docs/ARCHITECTURE-student.md 5.6
step 2): the decoder fine-tune on its runtime inputs.

For each line, the full student front end (PhonemeNet durations, the delivery-code melody model, the code-conditioned
F0Net) runs exactly as at runtime; its F0Net output is prepared by decoder_f0e (cents 0: the decoder will learn the
pitch it is given, so the +45-cent stopgap retires) and that [3, T] input is kept as 'f0e'. The teacher's decoder then
renders audio from the same durations and contour (teacher_render's resampling to its F0 rate), so the target's
harmonics sit at exactly the F0 our decoder's source receives. Written as a render dir (feat/<utt>.npz in the
teacher-render format + 'f0e', wav/<utt>.wav) beside a work dir whose manifests link to the corpus's, so train_decoder
reads it with --work <work> --f0e-from-feat.

    python -m tools.student.relabel --out ~/hdd/machine-learning/tts/student/relabel_8x4
"""
import argparse
import json
import time
from pathlib import Path

import numpy as np
import torch
from scipy.io import wavfile

import tools.student.data as sdata
from tools.student.data import TEACHER_F0_HOP, TEACHER_SR, student_frames
from tools.student import packed
from tools.paths import DATA


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    S = DATA / 'student'
    ap.add_argument('--out', required=True, help='work dir to create (render/ and manifests/ inside)')
    ap.add_argument('--stage1', default=f'{S}/stage3_snap_oracle/epoch_04.pt', help='code-conditioned F0Net')
    ap.add_argument('--lm', default=f'{S}/prosody_lm_snap_dcode_h8x4/best.pt')
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--manifests', nargs='+', default=['presets_train', 'presets_eval'])
    ap.add_argument('--shard', default='0/1')
    ap.add_argument('--repo', default='../StyleTTS2')
    ap.add_argument('--config', default='Models/GLaDOS/config.yml')
    ap.add_argument('--checkpoint', default='Models/GLaDOS/epoch_2nd_00079.pth')
    ap.add_argument('--device', default='cuda')
    args = ap.parse_args()
    from tools.corpus.styletts2_teacher import StyleTTS2Teacher
    from tools.student.eval_f0_words import load as load_coded
    from tools.student.full_student import Melody
    from tools.student.model import POS_CH, decoder_f0e, position_channels, style_channels
    dev = torch.device(args.device)
    phon, f0net, sproj, cb, code_dim = load_coded(args.stage1, dev)
    stats = torch.load(Path(args.stage1).expanduser(), map_location='cpu', weights_only=False)['config']['stats']
    melody = Melody(args.lm, cb, dev, fine_temp=1.0)
    out = Path(args.out).expanduser()
    (out / 'render' / 'feat').mkdir(parents=True, exist_ok=True); (out / 'render' / 'wav').mkdir(parents=True, exist_ok=True)
    w = Path(args.work)
    if not (out / 'manifests').exists():
        (out / 'manifests').symlink_to((w / 'manifests').resolve())
    k, n = map(int, args.shard.split('/'))
    rows = [json.loads(l) for m in args.manifests for l in open(w / 'manifests' / f'{m}.jsonl', encoding='utf-8')]
    rows = [r for i, r in enumerate(rows) if i % n == k and packed.exists(w / 'render' / 'feat' / f"{r['utt']}.npz")
            and not (out / 'render' / 'feat' / f"{r['utt']}.npz").exists()]
    print(f'{len(rows)} lines to relabel (shard {args.shard})', flush=True)
    teacher = StyleTTS2Teacher(repo=args.repo, config=args.config, checkpoint=args.checkpoint, device=args.device)
    teacher.alpha = 0.0
    t0 = time.time()
    for i, r in enumerate(rows):
        z = packed.load(w / 'render' / 'feat' / f"{r['utt']}.npz")
        tokens = z['tokens'].astype(np.int64)
        style = sdata.CENTROIDS[r['style']]
        with torch.no_grad():
            tok = torch.as_tensor(tokens, device=dev)[None]
            st = torch.as_tensor(style, device=dev)[None]
            s_phon, s_frame = sproj(st); films = sproj.films(st)
            feats, log_dur = phon(tok, torch.tensor([len(tokens)], device=dev), s_phon, films.get('dur'))
            dur = torch.round(torch.exp(log_dur[0])).clamp(min=1).long().cpu().numpy()
            frames = student_frames(dur, 24000, 256)
            fr = torch.as_tensor(frames, device=dev)
            x = torch.repeat_interleave(feats[0], fr, dim=-1)[None]
            T = x.shape[-1]
            x = torch.cat([x, style_channels(s_frame, T), position_channels(tok, fr[None], T),
                           melody(tokens, frames, feats[0], s_frame[0])], 1)
            raw = f0net(x, films.get('f0'))
            f0e = decoder_f0e(raw, 0.0)[0].float().cpu().numpy()                 # [3, T]: what the decoder gets
        L = 2 * int(dur.sum())
        src = (np.arange(T) + 0.5) * 256 / 24000
        dst = (np.arange(L) + 0.5) * TEACHER_F0_HOP / TEACHER_SR
        v = np.interp(dst, src, (f0e[1] > 0).astype(np.float64)) > 0.5
        f0 = np.where(v, np.exp(np.interp(dst, src, f0e[0])), 0.0).astype(np.float32)
        en = (np.interp(dst, src, f0e[2]) * stats['e_std'] + stats['e_mean']).astype(np.float32)
        if 'noise_seed' in r:
            teacher.rng.manual_seed(int(r['noise_seed']))
        y = teacher.synthesize(r['text'], r['phonemes'], ref_s=torch.as_tensor(style, device=dev)[None],
                               override={'dur': dur, 'f0': f0, 'energy': en})
        wavfile.write(out / 'render' / 'wav' / f"{r['utt']}.wav", TEACHER_SR, (np.clip(y, -1, 1) * 32767).astype(np.int16))
        np.savez(out / 'render' / 'feat' / f"{r['utt']}.npz", tokens=z['tokens'], dur=dur.astype(np.int16), f0=f0,
                 energy=en, style_ref=z['style_ref'], style_s=z['style_s'], style_cluster=z['style_cluster'],
                 f0e=f0e.astype(np.float32), dcode=np.int16(melody.last_dcode if melody.last_dcode is not None else -1))
        if i % 500 == 0:
            print(f'{i} / {len(rows)}, {time.time() - t0:.0f} s', flush=True)
    print('done', flush=True)


if __name__ == '__main__':
    main()
