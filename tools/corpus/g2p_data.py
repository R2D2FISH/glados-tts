"""Training data for a deep-phonemizer that writes the teacher's espeak-style IPA.

    python -m tools.corpus.g2p_data english --out ~/hdd/machine-learning/tts/g2p
    python -m tools.corpus.g2p_data hawaiian --out ~/hdd/machine-learning/tts/g2p \\
        --dict ~/hdd/machine-learning/tts/hawaiian_dict/parker.tsv ...

english   the deep-phonemizer's own word list (CMUdict-derived) plus every harvested
          street-name token, phonemized by espeak-ng exactly as the frontend does,
          so the model learns espeak's readings (and can be fixed by overrides).
hawaiian  Hawaiian words through tools.corpus.hawaiian (strict register, espeak
          alphabet): the harvested lexicon, the seed list, and the headwords of any
          dictionary tables given (their stress wins over the rules).

Writes <out>/<name>.tsv as lang<TAB>word<TAB>ipa. The data is derived from its
sources, so a table built with a copyrighted dictionary stays local: pass a
different --name for each data set (e.g. public / full) and keep both off git.
"""
import argparse
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WORD = re.compile(r"^[a-z][a-z'\-]*$")


def english(out: Path, work: Path, name: str):
    from tools.corpus.frontend import load_espeak, load_phonemizer
    dp = load_phonemizer(REPO / 'models' / 'en_us_cmudict_ipa_forward.pt')
    words = {w.lower() for w in dp.lang_phoneme_dict.get('en_us', {}) if WORD.match(w.lower())}
    for names in work.glob('regions/*/names.tsv'):
        for line in open(names, encoding='utf-8'):
            for tok in re.findall(r"[A-Za-z][a-z']+", line.split('\t')[0]):
                if WORD.match(tok.lower()):
                    words.add(tok.lower())
    words = sorted(words)
    espeak = load_espeak()
    rows = []
    for i in range(0, len(words), 5000):
        chunk = words[i:i + 5000]
        for w, p in zip(chunk, espeak.phonemize(chunk, njobs=8)):
            p = p.strip()
            if p and ' ' not in p:       # espeak splits a few words (abbreviations); skip those
                rows.append(('en_us', w, p))
    from tools.corpus.frontend import OVERRIDES, load_overrides
    over = load_overrides(OVERRIDES['espeak'])      # Spokane, Butte, ...: ours win over espeak
    rows = [(l, w, over.get(w, p)) for l, w, p in rows]
    path = out / f'{name}.tsv'
    with open(path, 'w', encoding='utf-8') as f:
        f.writelines(f'{a}\t{b}\t{c}\n' for a, b, c in rows)
    print(f'{path}: {len(rows)} English words ({len(over)} overrides applied)')


def hawaiian(out: Path, work: Path, name: str, dicts):
    from tools.corpus import hawaiian as hw
    words = set(hw.load_lexicon(Path(__file__).parent / 'data' / 'hawaiian_seed.txt'))
    for lex in work.glob('regions/*/hawaiian_lexicon.tsv'):
        words.update(hw.load_lexicon(lex))
    table = hw.load_pronunciation_tables(dicts) if dicts else {}
    words.update(table)
    rows, seen = [], set()
    for w in sorted(words):
        w = hw.normalize_okina(w)
        ipa = hw.to_ipa(w, 'strict', alphabet='espeak', table=table)
        if not ipa:
            continue
        # the bare spelling of a marked word reads like the marked one (as in the
        # frontend), so the model learns street-sign spellings (Kalanianaole) too
        for spelling in (w.lower(), hw.strip_marks(w).lower()):
            if spelling not in seen:
                seen.add(spelling)
                rows.append(('haw', spelling, ipa))
    path = out / f'{name}.tsv'
    with open(path, 'w', encoding='utf-8') as f:
        f.writelines(f'{a}\t{b}\t{c}\n' for a, b, c in rows)
    print(f'{path}: {len(rows)} Hawaiian words ({len(table)} from dictionary tables)')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('what', choices=['english', 'hawaiian'])
    ap.add_argument('--out', required=True)
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--name', help='output file stem (default: the data set name)')
    ap.add_argument('--dict', action='append', default=[], help='hawaiian: a pronunciation table (repeatable; first wins)')
    args = ap.parse_args()
    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    if args.what == 'english':
        english(out, Path(args.work), args.name or 'english')
    else:
        hawaiian(out, Path(args.work), args.name or 'hawaiian', [Path(d).expanduser() for d in args.dict])


if __name__ == '__main__':
    sys.path.insert(0, str(REPO))
    main()
