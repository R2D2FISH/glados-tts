"""Lexicon G2P with espeak's sentence context as mined rules, for the device: each word's form spoken alone (the
lexicon), a context table for the words whose form depends on their neighbours (function words, keyed by the next
word's first sound), and the word pairs / triples espeak merges into one word. Mined from espeak's whole-sentence
output on books, judged on a held-out book against that output (the models' training alphabet).

phonemizer phonemizes the text between punctuation marks separately, so a chunk between marks is the context unit.

    python -m tools.corpus.g2p_rules --train BOOK ... --test BOOK [--out rules.json]
"""
import argparse
import collections
import json
import re
from pathlib import Path

from rapidfuzz.distance import Levenshtein

from tools.corpus.frontend import STRESS, _ascii, load_espeak
from tools.corpus.g2p_context import gutenberg_sentences
from tools.corpus.normalize import normalize

WORD = re.compile(r"[A-Za-z]+(?:['-][A-Za-z]+)*")
PUNCT = re.compile(r'[;:,.!?¡¿—…"«»“”]')
VOWELS = set('aeiouɑɐɒæɔəɘɚɛɜɝɞɪʊʌɨʉᵻøœɶy')
MOVES = ((1, 1), (2, 1), (3, 1), (1, 2))       # (words, output tokens)
strip = lambda p: p.translate({ord(c): None for c in STRESS})


def sound(p):
    """'V' / 'C': the first sound of a phoneme string"""
    s = strip(p)
    return 'V' if s[:1] in VOWELS else 'C'


def chunks(text, ipa):
    """-> [(words, output tokens)] per punctuation chunk, or None when the chunk counts differ"""
    tc, pc = PUNCT.split(text), PUNCT.split(ipa)
    tc = [c for c in tc if WORD.search(c)]
    pc = [c.split() for c in pc if c.strip()]
    if len(tc) != len(pc):
        return None
    return [([w.lower() for w in WORD.findall(t)], p) for t, p in zip(tc, pc)]


def align(words, toks, iso):
    """monotonic alignment of words to output tokens (merges: 2-3 words in one token; splits: one word, 2 tokens)
    -> [(i, k, j, m)] or None"""
    n, t = len(words), len(toks)
    INF = float('inf')
    cost = [[INF] * (t + 1) for _ in range(n + 1)]
    back = [[None] * (t + 1) for _ in range(n + 1)]
    cost[0][0] = 0.0
    for i in range(n + 1):
        for j in range(t + 1):
            if cost[i][j] == INF:
                continue
            for k, m in MOVES:
                if i + k > n or j + m > t:
                    continue
                a, b = strip(''.join(iso[w] for w in words[i:i + k])), strip(''.join(toks[j:j + m]))
                c = cost[i][j] + Levenshtein.normalized_distance(a, b) + (0 if (k, m) == (1, 1) else 0.15)
                if c < cost[i + k][j + m]:
                    cost[i + k][j + m], back[i + k][j + m] = c, (i, j, k, m)
    if back[n][t] is None or cost[n][t] / max(1, n) > 0.5:
        return None
    out, (i, j) = [], (n, t)
    while (i, j) != (0, 0):
        pi, pj, k, m = back[i][j]
        out.append((pi, k, pj, m)); i, j = pi, pj
    return out[::-1]


def pos(words, i):
    """'S' chunk start, 'L' last word, 'M' between (a one-word chunk is 'S')"""
    return 'S' if i == 0 else 'L' if i == len(words) - 1 else 'M'


def nxt(words, i, iso):
    return sound(iso[words[i]]) if i < len(words) else 'E'


class Rules:
    def __init__(self, ctx=None, merges=None):
        self.ctx = ctx or {}           # 'word|next|position' or 'word|next' (the back-off) -> form
        self.merges = merges or {}     # 'w1 w2[ w3]|next' -> merged form

    def chunk(self, words, iso):
        out, i = [], 0
        while i < len(words):
            for k in (3, 2):
                key = ' '.join(words[i:i + k]) + '|' + nxt(words, i + k, iso)
                if i + k <= len(words) and key in self.merges:
                    out.append(self.merges[key]); i += k
                    break
            else:
                w, nx = words[i], nxt(words, i + 1, iso)
                out.append(self.ctx.get(f'{w}|{nx}|{pos(words, i)}', self.ctx.get(f'{w}|{nx}', iso[w]))); i += 1
        return out


def mine(data, iso, min_count=3):
    """data: [(words, toks)] chunks -> Rules: context forms where they differ from the lexicon's, merges espeak makes
    more often than not"""
    forms = collections.defaultdict(collections.Counter)
    pair = collections.defaultdict(collections.Counter)    # 'w1 w2|next' -> {merged form or None}
    n_al = n_bad = 0
    for words, toks in data:
        al = align(words, toks, iso)
        if al is None:
            n_bad += 1; continue
        n_al += 1
        merged_at = {}
        for i, k, j, m in al:
            if k > 1:
                merged_at[i] = (k, toks[j])
            elif m == 1:
                nx = nxt(words, i + 1, iso)
                forms[f'{words[i]}|{nx}'][toks[j]] += 1
                forms[f'{words[i]}|{nx}|{pos(words, i)}'][toks[j]] += 1
        for i in range(len(words) - 1):
            for k in (2, 3):
                if i + k > len(words):
                    continue
                key = ' '.join(words[i:i + k]) + '|' + nxt(words, i + k, iso)
                mk = merged_at.get(i)
                pair[key][mk[1] if mk and mk[0] == k else None] += 1
    ctx = {}
    for key, c in sorted(forms.items(), key=lambda kv: kv[0].count('|')):     # back-off keys first
        f, n = c.most_common(1)[0]
        parts = key.split('|')
        fallback = ctx.get('|'.join(parts[:2]), iso[parts[0]]) if len(parts) == 3 else iso[parts[0]]
        if f != fallback and n >= min_count and n / sum(c.values()) > 0.5:
            ctx[key] = f
        elif len(parts) == 3 and fallback != iso[parts[0]] and f == iso[parts[0]] and n >= min_count and n / sum(c.values()) > 0.5:
            ctx[key] = f                                                         # the position undoes the back-off
    merges = {}
    for key, c in pair.items():
        f, n = c.most_common(1)[0]
        if f is not None and n >= min_count and n / sum(c.values()) > 0.5:
            merges[key] = f
    print(f'mined from {n_al} chunks ({n_bad} unaligned): {len(ctx)} context forms over '
          f'{len({k.split("|")[0] for k in ctx})} words, {len(merges)} merges')
    return Rules(ctx, merges)


def evaluate(name, data, iso, rules):
    base, pred = Rules(), rules
    for label, r in (('lexicon only', base), ('lexicon + rules', pred)):
        exact = chars = errs = 0
        for words, toks in data:
            p = ' '.join(r.chunk(words, iso)); t = ' '.join(toks)
            exact += p == t; chars += len(t); errs += Levenshtein.distance(p, t)
        print(f'  {name}, {label}: chunks exact {exact / len(data) * 100:.1f}% of {len(data)}, '
              f'character error rate {errs / chars * 100:.2f}%')


def load(books, es, max_sent):
    sents = []
    for b in books:
        s = gutenberg_sentences(b)
        sents += s[::max(1, len(s) // max_sent)][:max_sent]
    spoken = [_ascii(normalize(s)) for s in sents]
    whole = es.phonemize(spoken)
    data = []
    for s, p in zip(spoken, whole):
        c = chunks(s, p)
        if c:
            data += [ch for ch in c if ch[0]]
    return data


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--train', nargs='+', required=True)
    ap.add_argument('--test', nargs='+', required=True)
    ap.add_argument('--max', type=int, default=4000, help='sentences per book')
    ap.add_argument('--out')
    a = ap.parse_args()
    es = load_espeak()
    train, test = load(a.train, es, a.max), load(a.test, es, a.max)
    words = sorted({w for ws, _ in train + test for w in ws})
    iso = dict(zip(words, (p.strip() for p in es.phonemize(words))))
    # a word espeak splits in two on its own (rare) keeps its whole form
    rules = mine(train, iso)
    evaluate('train', train, iso, rules)
    evaluate('held-out', test, iso, rules)
    # what still differs on the held-out book
    miss = collections.Counter()
    for ws, toks in test:
        p = rules.chunk(ws, iso)
        if ' '.join(p) != ' '.join(toks):
            al = align(ws, toks, iso) or []
            for i, k, j, m in al:
                got = ' '.join(rules.chunk(ws[i:i + k] + ws[i + k:i + k + 1], iso)[:1]) if k == 1 else None
                want = ' '.join(toks[j:j + m])
                if k == 1 and m == 1 and got != want:
                    miss[(ws[i], nxt(ws, i + 1, iso), got, want)] += 1
                elif k > 1:
                    key = ' '.join(ws[i:i + k]) + '|' + nxt(ws, i + k, iso)
                    if rules.merges.get(key) != want:
                        miss[(' '.join(ws[i:i + k]), 'merge', rules.merges.get(key), want)] += 1
    print('  most common remaining differences (word, next, predicted, espeak):')
    for (w, n, g, t), c in miss.most_common(20):
        print(f'    {c:4d}  {w} [{n}]  {g} -> {t}')
    if a.out:
        json.dump({'context': rules.ctx, 'merges': rules.merges}, open(a.out, 'w'), ensure_ascii=False, indent=0)


if __name__ == '__main__':
    main()
