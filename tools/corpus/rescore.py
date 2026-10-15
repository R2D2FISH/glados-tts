"""Re-judge filter scores from the stored Whisper transcripts, without re-running ASR.

    python -m tools.corpus.rescore --raw corpus_work/render --max-cer 0.12

tools/corpus/filter.py compares Whisper's words with the text by word error rate.
On this corpus that mostly measures formatting: Whisper writes "569-18" and
"US-56" where the text says "five sixty nine eighteen" and "U S fifty six", and
it can't spell Hawaiian names. Here both sides go through our normalizer (so
digits become the same words), Hawaiian words (the frontend's classifier) are
removed from both, and the score is the character error rate the spec asks for.
Numbers are left out of the comparison too: Whisper's digits ("November 21",
"3095") can't be mapped back to one reading, and the teacher reads our own words.
Other checks: speaker and speaking rate are skipped on clips under --short seconds
(an embedding or a rate ratio means little on "Fourth floor."); pitch level is
judged against the real lines' median with a wider window (one clip of the real
voice spans ~2.8 semitones), the rest (pitch spread, pauses) as the filter set them.
Writes <raw>/scores_cer.tsv and prints keep rates.
"""
import argparse
import collections
import csv
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def lev(a, b, ins_cost=1):
    """Edit distance from reference a to hypothesis b; ins_cost=0 ignores extra
    characters in b (Whisper's attempts at the Hawaiian words we removed)."""
    d = [j * ins_cost for j in range(len(b) + 1)]
    for i, x in enumerate(a, 1):
        p, d[0] = d[0], i
        for j, y in enumerate(b, 1):
            p, d[j] = d[j], min(d[j] + 1, d[j - 1] + ins_cost, p + (x != y))
    return min(d) if ins_cost == 0 else d[-1]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--raw', default='corpus_work/render')
    ap.add_argument('--max-cer', type=float, default=0.12)
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--short', type=float, default=1.5, help='seconds; shorter clips skip speaker and rate checks')
    ap.add_argument('--short-rate', type=float, default=3.0,
                    help='seconds; shorter clips skip the rate check (edge silence makes short lines look slow)')
    ap.add_argument('--ref-f0-hz', type=float, default=158.0, help="the real lines' median pitch (filter log)")
    ap.add_argument('--max-f0-shift', type=float, default=3.0, help='semitones')
    args = ap.parse_args()

    from unidecode import unidecode
    from tools.corpus.hawaiian import HawaiianClassifier, load_lexicon, normalize_okina
    from tools.corpus.normalize import LETTER, normalize
    data = Path(__file__).parent / 'data'
    seed = load_lexicon(data / 'hawaiian_seed.txt')
    words = list(seed)
    for lex in Path(args.work).glob('regions/*/hawaiian_lexicon.tsv'):
        words += load_lexicon(lex)
    from tools.corpus.frontend import load_phonemizer
    english = load_phonemizer(REPO / 'models' / 'en_us_cmudict_ipa_forward.pt').lang_phoneme_dict['en_us'].keys()
    clf = HawaiianClassifier(words, english, trusted=seed, table={})

    NUMBER_WORDS = set('zero oh one two three four five six seven eight nine ten eleven twelve thirteen fourteen '
                       'fifteen sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty '
                       'ninety hundred thousand million billion point first second third fourth fifth sixth seventh '
                       'eighth ninth tenth eleventh twelfth thirteenth fourteenth fifteenth sixteenth seventeenth '
                       'eighteenth nineteenth twentieth thirtieth fortieth fiftieth sixtieth seventieth eightieth '
                       'ninetieth hundredth thousandth and'.split())

    def canon(text, info=None):
        if info is None:
            text = re.sub(r'\S*\d\S*', ' ', text)    # Whisper's digit tokens: nothing to compare against
        text = normalize(normalize_okina(text)).replace(LETTER, '')
        out = []
        for w in re.findall(r"[A-Za-zÀ-ɏʻ']+", text):
            if clf.register(w):                    # Hawaiian: Whisper can't spell it
                if info is not None:
                    info['hawaiian'] = True
                continue
            if info is not None and w.lower() in NUMBER_WORDS:
                info['numbers'] = True
                continue
            w = unidecode(w).lower().replace("'", '')
            if w:
                out.append(w)
        s = ' '.join(out)
        s = re.sub(r'\bon to\b', 'onto', s)
        return s

    raw = Path(args.raw)
    rows = list(csv.DictReader(open(raw / 'scores.tsv', encoding='utf-8'), delimiter='\t',
                               quoting=csv.QUOTE_NONE, escapechar='\\'))
    for r in rows:
        info = {}
        ref, hyp = canon(r['text'], info), canon(r.get('asr') or '')
        a, b = ref.replace(' ', ''), hyp.replace(' ', '')
        # with Hawaiian words removed from the reference, only what's missing or wrong counts
        r['cer'] = f"{lev(a, b, 0 if info else 1) / max(1, len(a)):.3f}" if a else '0'
        reasons = [x for x in r['reasons'].split(',') if x and x not in ('wer', 'pitch_level')]
        if float(r['seconds']) < args.short:
            reasons = [x for x in reasons if x != 'speaker']
        if float(r['seconds']) < args.short_rate:
            reasons = [x for x in reasons if x != 'rate']
        import math
        f0 = float(r['f0_med']) if r['f0_med'] not in ('', 'nan') else float('nan')
        ref_st = 12 * math.log2(args.ref_f0_hz / 440)
        if not math.isnan(f0) and abs(f0 - ref_st) > args.max_f0_shift:
            reasons.append('pitch_level')
        if float(r['cer']) > args.max_cer:
            reasons.append('cer')
        r['reasons'] = ','.join(reasons)
        r['keep'] = '0' if reasons else '1'
    with open(raw / 'scores_cer.tsv', 'w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, rows[0].keys(), delimiter='\t', quoting=csv.QUOTE_NONE, escapechar='\\')
        w.writeheader()
        w.writerows(rows)
    kept = [r for r in rows if r['keep'] == '1']
    hours = lambda rs: sum(float(r['seconds']) for r in rs) / 3600
    print(f'kept {len(kept)}/{len(rows)} ({len(kept) / len(rows):.1%}), {hours(kept):.1f} of {hours(rows):.1f} h')
    print('reasons:', collections.Counter(x for r in rows for x in r['reasons'].split(',') if x).most_common())
    by = collections.defaultdict(lambda: [0, 0])
    for r in rows:
        by[r['kind']][0] += 1
        by[r['kind']][1] += r['keep'] == '1'
    print('keep by category:', ', '.join(f'{k} {v[1] / v[0]:.0%}' for k, v in sorted(by.items())))
    (raw / 'keep.txt').write_text(''.join(r['id'] + '\n' for r in kept))
    print(f'kept utterance ids: {raw / "keep.txt"}')


if __name__ == '__main__':
    sys.path.insert(0, str(REPO))
    main()
