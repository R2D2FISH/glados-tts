"""How much espeak's sentence context matters for a lexicon G2P: each sentence phonemized whole (what the corpus and the
models used) vs word by word (each word looked up on its own, as a lexicon on the device would). Per word: identical,
stress-only difference, or a segmental difference; and the words responsible.

    python -m tools.corpus.g2p_context [--gutenberg FILE ...] [--manifest NAME ...] [--max 3000]
"""
import argparse
import collections
import json
import re
from pathlib import Path

from tools.corpus.frontend import STRESS, _ascii, load_espeak
from tools.corpus.normalize import normalize

WORD = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)*")


def gutenberg_sentences(path):
    t = Path(path).read_text(encoding='utf-8', errors='replace').replace('\r', '')
    a, b = t.find('*** START OF'), t.find('*** END OF')
    t = t[t.find('\n', a) + 1:b] if a >= 0 and b > a else t
    t = re.sub(r'_([^_]+)_', r'\1', t)                         # Gutenberg italics
    paras = [re.sub(r'\s+', ' ', p).strip() for p in re.split(r'\n\s*\n', t)]
    out = []
    for p in paras:
        if len(p) < 20 or p.isupper():
            continue
        out += [s.strip() for s in re.split(r'(?<=[.!?])\s+(?=["“A-Z])', p) if len(WORD.findall(s)) >= 3]
    return out


def main():
    from tools.paths import DATA
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--gutenberg', nargs='*', default=[])
    ap.add_argument('--manifest', nargs='*', default=[])
    ap.add_argument('--max', type=int, default=3000, help='sentences per source')
    a = ap.parse_args()
    es = load_espeak()
    sources = {Path(g).stem: gutenberg_sentences(g) for g in a.gutenberg}
    for m in a.manifest:
        sources[m] = [json.loads(l).get('spoken') or json.loads(l)['text'] for l in open(DATA / f'corpus_work/manifests/{m}.jsonl')]
    for name, sents in sources.items():
        sents = sents[::max(1, len(sents) // a.max)][:a.max]
        spoken = [_ascii(normalize(s)) for s in sents]
        whole = es.phonemize(spoken)
        words = sorted({w.lower() for s in spoken for w in WORD.findall(s)})
        iso = dict(zip(words, (p.strip() for p in es.phonemize(words))))
        n = {'same': 0, 'stress': 0, 'segment': 0}
        by_word = collections.Counter(); seg_word = collections.Counter(); forms = collections.defaultdict(collections.Counter)
        used = skipped = 0
        for s, ps in zip(spoken, whole):
            ws = [w.lower() for w in WORD.findall(s)]
            pw = [p for p in re.sub(r'[^\w\sˈˌːəɚɛɜɪʊʌɔæɑɒɐɾɹθðʃʒŋɡʔɬᵻ̩ʲ]', ' ', ps).split() if p]
            if len(pw) != len(ws):
                skipped += 1; continue
            used += 1
            for w, p in zip(ws, pw):
                q = iso[w]
                if p == q:
                    n['same'] += 1
                elif p.translate({ord(c): None for c in STRESS}) == q.translate({ord(c): None for c in STRESS}):
                    n['stress'] += 1; by_word[w] += 1; forms[w][(q, p)] += 1
                else:
                    n['segment'] += 1; by_word[w] += 1; seg_word[w] += 1; forms[w][(q, p)] += 1
        tot = sum(n.values())
        print(f'\n== {name}: {used} sentences ({skipped} skipped: word count mismatch), {tot} words, {len(words)} distinct')
        print(f'   in context same as alone: {n["same"] / tot * 100:.1f}%; stress only differs {n["stress"] / tot * 100:.1f}%; '
              f'segments differ {n["segment"] / tot * 100:.1f}%; {len(by_word)} distinct words ever differ')
        cum = 0
        diff_tot = n['stress'] + n['segment']
        for k, (w, c) in enumerate(by_word.most_common(25)):
            cum += c
            top = ', '.join(f'{q}->{p} x{m}' for (q, p), m in forms[w].most_common(2))
            print(f'   {w:10s} {c:5d} ({cum / max(1, diff_tot) * 100:4.0f}% cum)  {top}')


if __name__ == '__main__':
    main()
