"""Prepare the real GLaDOS lines for StyleTTS2 fine-tuning (Configs/config_ft.yml format).

    python -m tools.teacher.prep_styletts2 --out corpus/styletts2_ft

Writes 24 kHz PCM wavs plus train_list.txt / val_list.txt (`file|espeak IPA|speaker`).
Speakers: 0 = glados_p2, 1 = glados_p1. The lines in corpus/holdout.tsv become the
validation list and never enter training. Text is phonemized with espeak-ng the
way StyleTTS2 was trained (stress marks, punctuation kept).
"""
import argparse
import csv
import os
import re
from concurrent.futures import ProcessPoolExecutor

import librosa
import numpy as np
import soundfile as sf

SR = 24000
SPEAKERS = {'glados_p2': 0, 'glados_p1': 1}

# In the hand transcripts a hyphen between words usually marks a break or cut-off
# ("chamber-is", "doesn't-i"); espeak would glue those words together, so they become
# an em dash, which StyleTTS2 has a token for. These are ordinary compounds instead:
COMPOUNDS = {'asbestos-lined', 'boo-hoo', 'computer-aided', 'full-time', 'gamma-leaking', 'high-energy',
             'hunter-gatherers', 'neck-bearded',
             'intra-dimensional', 'live-fire', 'non-testing', 'self-contained', 'semi-rare',
             'super-colliding', 't-shirt'}


def mark_breaks(text):
    def sub(m):
        w = m.group(0)
        return w.replace('-', ' ') if w.lower() in COMPOUNDS else re.sub(r'-+', ' — ', w)
    return re.sub(r"[A-Za-z']+(?:-+[A-Za-z']+)+", sub, text)


def convert(job):
    src, dst = job
    a, sr = sf.read(src, dtype='float32')
    if a.ndim > 1:
        a = a.mean(1)
    a = librosa.resample(a, orig_sr=sr, target_sr=SR)
    a, _ = librosa.effects.trim(a, top_db=40)
    a = np.pad(a, int(0.05 * SR))  # 50 ms of silence either side, as in LibriTTS
    a *= 10 ** (-1 / 20) / max(1e-4, np.abs(a).max())  # peak -1 dBFS
    sf.write(dst, a, SR, subtype='PCM_16')
    return len(a) / SR


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--data', default='../ForwardTacotron/datasets/GLaDOS')
    ap.add_argument('--holdout', default='corpus/holdout.tsv')
    ap.add_argument('--out', default='corpus/styletts2_ft')
    ap.add_argument('--min-seconds', type=float, default=1.0,
                    help='shorter clips crash the style encoder and carry little prosody')
    args = ap.parse_args()

    import phonemizer
    from nltk.tokenize import word_tokenize
    espeak = phonemizer.backend.EspeakBackend(language='en-us', preserve_punctuation=True, with_stress=True)

    hold = {r['id'] for r in csv.DictReader(open(args.holdout, encoding='utf-8'), delimiter='\t',
                                             quoting=csv.QUOTE_NONE)}
    rows = []
    for line in open(os.path.join(args.data, 'metadata.csv'), encoding='utf-8-sig'):
        p = line.rstrip('\n').split('|')
        src = os.path.join(args.data, 'wavs', p[0] + '.wav')
        if len(p) >= 3 and p[-2] in SPEAKERS and os.path.exists(src):
            rows.append((p[0], p[-2], p[-1], src))

    os.makedirs(os.path.join(args.out, 'wavs'), exist_ok=True)
    with ProcessPoolExecutor() as ex:
        secs = list(ex.map(convert, [(r[3], os.path.join(args.out, 'wavs', r[0] + '.wav')) for r in rows], chunksize=8))
    ipa = espeak.phonemize([mark_breaks(r[2]) for r in rows])
    train, val, short = [], [], 0
    for (fid, spk, _, _), ps, s in zip(rows, ipa, secs):
        if s < args.min_seconds + 0.1:
            short += 1
            continue
        line = f'{fid}.wav|{" ".join(word_tokenize(ps))}|{SPEAKERS[spk]}\n'
        (val if fid in hold else train).append(line)
    for name, lines in (('train_list.txt', train), ('val_list.txt', val)):
        open(os.path.join(args.out, name), 'w', encoding='utf-8').writelines(lines)
    hours = sum(s for (fid, *_), s in zip(rows, secs) if fid not in hold and s >= args.min_seconds + 0.1) / 3600
    print(f'{args.out}: train {len(train)} lines ({hours:.2f} h), val {len(val)}, skipped {short} short clips')


if __name__ == '__main__':
    main()
