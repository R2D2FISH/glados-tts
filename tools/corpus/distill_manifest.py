"""Manifest of extra text for distilling the teacher's PROSODY only (render --prosody-only): durations, F0, energy,
no audio. The student's melody model (tools/student/prosody_lm.py) overfits the ~8.5k corpus texts within 10-15
epochs; the teacher's prosody path is cheap (no decoder), so more text is the obvious lever.

Sentences from plain-text books (passages.prose_from_text: Project Gutenberg boilerplate stripped, short neighbours
paired), minus any text already in the corpus manifests (no leakage into the held-out lines), phonemised with the
corpus frontend (espeak style), one preset per item (weights below), 1.0x speed. Rows match the preset manifest
(utt <id>_a100_p<preset>, preset, style cluster, noise_seed).

    python -m tools.corpus.distill_manifest --books ~/hdd/machine-learning/tts/gutenberg --n 60000 \
        --out corpus_work/manifests/distill_books.jsonl
    python -m tools.corpus render --manifest corpus_work/manifests/distill_books.jsonl --out corpus_work/render_distill \
        --styles ~/hdd/machine-learning/tts/style_clusters/clustering.npz --prosody-only
"""
import argparse
import hashlib
import json
import random
from pathlib import Path

from tools.corpus.passages import prose_from_text
from tools.corpus.preset_manifest import CLUSTER, PRESETS
from tools.paths import DATA

WEIGHTS = (2, 2, 4, 2, 1)       # sarcasm, announcer, deadpan, taunt, rant: every preset well covered, deadpan most


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--books', required=True, help='folder of .txt books')
    ap.add_argument('--n', type=int, default=60000)
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--seeds', default=str(DATA / 'style_clusters/preset_seeds.json'))
    ap.add_argument('--out', required=True)
    ap.add_argument('--batch', type=int, default=256)
    ap.add_argument('--seed', type=int, default=0)
    args = ap.parse_args()
    from tools.corpus.frontend import Frontend
    rng = random.Random(args.seed)
    seeds = json.load(open(Path(args.seeds).expanduser()))
    seen = set()
    for m in Path(args.work, 'manifests').glob('*.jsonl'):
        if m.name.startswith('distill'):
            continue
        for line in open(m, encoding='utf-8'):
            seen.add(json.loads(line)['text'].strip().lower())
    items, texts = [], set()
    for book in sorted(Path(args.books).expanduser().glob('*.txt')):
        for it in prose_from_text(book, category='books', seed=args.seed):
            t = it['text'].strip()
            if t.lower() in seen or t in texts:
                continue
            texts.add(t)
            items.append(it)
    rng.shuffle(items)
    items = items[:args.n]
    print(f'{len(items)} new sentences ({len(texts)} candidates; {len(seen)} corpus texts excluded)', flush=True)
    fe = Frontend(alphabet='espeak')
    out = open(args.out, 'w', encoding='utf-8')
    n = 0
    for s in range(0, len(items), args.batch):
        chunk = items[s:s + args.batch]
        phon = fe.batch([it['text'] for it in chunk])
        for it, ph in zip(chunk, phon):
            if not ph or ('ˈ' not in ph and 'ˌ' not in ph):
                continue
            p = rng.choices(range(len(PRESETS)), weights=WEIGHTS)[0]
            c = CLUSTER[PRESETS[p]]
            iid = hashlib.sha1(f"distill|{it['text']}".encode()).hexdigest()[:12]
            out.write(json.dumps({**it, 'id': iid, 'spoken': fe.spoken(it['text']), 'phonemes': ph, 'alpha': 1.0,
                                  'utt': f'{iid}_a100_p{p}', 'preset': p, 'style': c,
                                  'noise_seed': seeds[str(c)]['seed'], 'tags': it['tags'] + ['distill']},
                                 ensure_ascii=False) + '\n')
            n += 1
        if s % (args.batch * 20) == 0:
            print(f'phonemised {s + len(chunk)}/{len(items)}', flush=True)
    out.close()
    print(f'{n} rows -> {args.out}')


if __name__ == '__main__':
    main()
