"""The device G2P's lexicon: espeak's form of each word spoken alone (the frontend's target alphabet) over english.tsv
plus a book vocabulary, and the fallbacks for words still missing (hyphen compounds, possessives, British spellings)
before the OOV model. Judged on held-out books against espeak's own form of each missing word.

    python -m tools.corpus.g2p_lexicon build --books DIR --exclude pg174 pg84 pg2701 --out LEXICON.tsv
    python -m tools.corpus.g2p_lexicon test LEXICON.tsv --books BOOK ...
"""
import argparse
import collections
import re
from pathlib import Path

from tools.corpus.frontend import STRESS, _ascii, load_espeak
from tools.corpus.g2p_context import gutenberg_sentences
from tools.corpus.normalize import normalize

WORD = re.compile(r"[A-Za-z]+(?:['-][A-Za-z]+)*")
# British -> American spellings espeak's en-us lexicon knows (applied in order, first hit that is in the lexicon wins)
BRITISH = [(r'our(s?|ed|ing|able|ably|ite|ites|er|ers)$', r'or\1'), (r'is(e|es|ed|ing|ation|ations)$', r'iz\1'),
           (r'ys(e|es|ed|ing)$', r'yz\1'), (r're(s?)$', r'er\1'), (r'([aeiou])ll(ed|ing|er|ers)$', r'\1l\2'),
           (r'ogue(s?)$', r'og\1'), (r'ence(s?)$', r'ense\1'), (r'ae', 'e'), (r'oe', 'e')]


def book_words(paths):
    c = collections.Counter()
    for p in paths:
        for s in gutenberg_sentences(p):
            c.update(w.lower() for w in WORD.findall(_ascii(normalize(s))))
    return c


def read_lexicon(path):
    lex = {}
    for line in open(path, encoding='utf-8'):
        lang, w, p = line.rstrip('\n').split('\t')
        if lang == 'en_us':
            lex[w.lower()] = p
    return lex


def possessive(stem_ipa):
    """'s after a word: ᵻz after s z ʃ ʒ, s after voiceless, z otherwise. espeak isn't consistent here (ship's ʃˈɪps,
    mate's mˈeɪtz), so the lexicon carries the books' possessives as espeak says them and this only covers the rest."""
    s = stem_ipa.translate({ord(c): None for c in STRESS})
    return stem_ipa + ('ᵻz' if s[-1:] in 'szʃʒ' else 's' if s[-1:] in 'ptkfθ' else 'z')


def fallback(w, lex):
    """-> (ipa, rule) for a word not in the lexicon, or (None, None)"""
    if w.endswith("'s") and w[:-2] in lex:
        return possessive(lex[w[:-2]]), 'possessive'
    if w.endswith("s'") and w[:-1] in lex:
        return lex[w[:-1]], 'plural possessive'
    if '-' in w:
        parts = w.split('-')
        if all(p in lex or fallback(p, lex)[0] for p in parts):
            # espeak reads the compound as one word: parts joined, a leading "to-" reduced (to-night tənˈaɪt)
            forms = [lex.get(p) or fallback(p, lex)[0] for p in parts]
            forms = ['tə' if p == 'to' and k + 1 < len(parts) else f for k, (p, f) in enumerate(zip(parts, forms))]
            return ''.join(forms), 'hyphen'
    for pat, rep in BRITISH:
        a = re.sub(pat, rep, w)
        if a != w and a in lex:
            return lex[a], 'british'
    return None, None


def build(a):
    es = load_espeak()
    books = [p for p in sorted(Path(a.books).glob('*.txt')) if p.stem not in set(a.exclude)]
    c = book_words(books)
    base = read_lexicon(a.base)
    new = sorted(w for w, n in c.items() if n >= a.min_count and w not in base)
    print(f'{len(books)} books, {len(c)} distinct words; english.tsv {len(base)}; adding {len(new)} (count >= {a.min_count})')
    ipa = es.phonemize(new)
    lex = dict(base)
    lex.update({w: p.strip() for w, p in zip(new, ipa) if p.strip()})
    with open(a.out, 'w', encoding='utf-8') as f:
        f.writelines(f'en_us\t{w}\t{lex[w]}\n' for w in sorted(lex))
    print(f'{a.out}: {len(lex)} words')


def test(a):
    es = load_espeak()
    lex = read_lexicon(a.lexicon)
    for b in a.books:
        c = book_words([b])
        miss = {w: n for w, n in c.items() if w not in lex}
        tot = sum(c.values())
        words = sorted(miss)
        truth = dict(zip(words, (p.strip() for p in es.phonemize(words))))
        by = collections.Counter(); ok = collections.Counter(); left = collections.Counter()
        for w, n in miss.items():
            p, rule = fallback(w, lex)
            if p is None:
                left[w] = n; by['none'] += n; continue
            by[rule] += n; ok[rule] += n * (p == truth[w])
        print(f'{Path(b).stem}: {tot} words; missing from the lexicon {sum(miss.values()) / tot * 100:.2f}% '
              f'({len(miss)} distinct)')
        for r in ('possessive', 'plural possessive', 'hyphen', 'british'):
            if by[r]:
                print(f'   {r:18s} {by[r] / tot * 100:.2f}% of words, same as espeak {ok[r] / by[r] * 100:.0f}%')
        print(f'   left for the OOV model {by["none"] / tot * 100:.2f}% of words, e.g. {[w for w, _ in left.most_common(15)]}')
        bad = [(w, fallback(w, lex)[0], truth[w]) for w in miss if fallback(w, lex)[0] not in (None, truth[w])]
        for w, p, t in sorted(bad, key=lambda x: -miss[x[0]])[:6]:
            print(f'     {w}: {p} vs espeak {t}')


def main():
    from tools.paths import DATA
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest='cmd', required=True)
    b = sp.add_parser('build')
    b.add_argument('--books', required=True)
    b.add_argument('--exclude', nargs='*', default=[])
    b.add_argument('--base', default=str(DATA / 'g2p/english.tsv'))
    b.add_argument('--min-count', type=int, default=2)
    b.add_argument('--out', required=True)
    t = sp.add_parser('test')
    t.add_argument('lexicon')
    t.add_argument('--books', nargs='+', required=True)
    a = ap.parse_args()
    (build if a.cmd == 'build' else test)(a)


if __name__ == '__main__':
    main()
