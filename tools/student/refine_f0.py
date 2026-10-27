"""The teacher's F0 refined on its own audio, at the student's STFT frame centres, for the harmonic-plus-noise decoder.

The F0 track the teacher is conditioned on (its predictor's output, at hop 300, resampled to (n + 0.5) * hop and
then 7-tap smoothed by teacher_f0e) is not exactly the pitch of the harmonics in its wav: frame-wise it is off by
+-23 c (quartiles), and the frames sit half a frame late against the STFT. Harmonic k drifts k times that, so the
HN head's phase correction learned to rotate by up to 0.6 rad per frame on 2-5 kHz harmonics: invented phase again,
heard as grit (stage2_384x16_hn at 10k: the noise gate fully closed, aperiodicity back at the plain decoder's).
Refined here with pyworld.stonemask, starting from the teacher track (voicing kept, refinements over 200 c rejected),
at frame n = n * hop / sr (torch.stft center=True). Needed rotation (40 eval lines, rad/frame, 0-1/1-2/2-5 kHz):
0.34/1.08/1.47 -> 0.17/0.52/1.03.

    python -m tools.student.refine_f0 --out ~/hdd/machine-learning/tts/student/f0_refined
writes <utt>.npy (float32 Hz per student frame, 0 = unvoiced) for every presets_train / presets_eval line.
"""
import argparse
import json
from multiprocessing import Pool
from pathlib import Path

import numpy as np
from scipy.io import wavfile

from tools.student.data import load_item
from tools.student import packed

MAX_CENTS = 200.0


def refine(it, wav, sr, hop):
    import pyworld as pw
    fs, w = packed.read_wav(wav)
    x = w.astype(np.float64) / 32768
    T = int(it.frames.sum())
    f0 = np.where(it.voiced[:T] > 0, np.exp(it.log_f0[:T]), 0.0).astype(np.float64)
    t = np.arange(T) * hop / sr
    fr = pw.stonemask(x, f0, t, fs)
    ok = (f0 > 0) & (fr > 0) & (np.abs(1200 * np.log2(np.maximum(fr, 1) / np.maximum(f0, 1))) < MAX_CENTS)
    return np.where(ok, fr, f0).astype(np.float32)


def job(a):
    feat, wav, out, sr, hop = a
    if out.exists():
        return 0
    it = load_item(feat, sr, hop)
    if it is None:
        return 0
    np.save(out, refine(it, wav, sr, hop))
    return 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--render', default='corpus_work/render')
    ap.add_argument('--manifests', nargs='+', default=['corpus_work/manifests/presets_train.jsonl', 'corpus_work/manifests/presets_eval.jsonl'])
    ap.add_argument('--sr', type=int, default=24000)
    ap.add_argument('--hop', type=int, default=256)
    ap.add_argument('--workers', type=int, default=8)
    args = ap.parse_args()
    out = Path(args.out).expanduser(); out.mkdir(parents=True, exist_ok=True)
    r = Path(args.render)
    jobs = []
    for m in args.manifests:
        for l in open(m, encoding='utf-8'):
            u = json.loads(l)['utt']
            if packed.exists(r / 'feat' / f'{u}.npz') and packed.exists(r / 'wav' / f'{u}.wav'):
                jobs.append((r / 'feat' / f'{u}.npz', r / 'wav' / f'{u}.wav', out / f'{u}.npy', args.sr, args.hop))
    print(f'{len(jobs)} lines', flush=True)
    done = 0
    with Pool(args.workers) as p:
        for i, n in enumerate(p.imap_unordered(job, jobs, chunksize=16)):
            done += n
            if i % 2000 == 0:
                print(f'{i} / {len(jobs)}', flush=True)
    print(f'{done} written -> {out}', flush=True)


if __name__ == '__main__':
    main()
