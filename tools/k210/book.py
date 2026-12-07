"""A Gutenberg book for the board's streaming demo: /TTS/BOOK.TXT, the book's sentences one per line (raw UTF-8: the device
normalizes, splits and phonemizes them itself), a blank line between paragraphs, after a first line '# <title>'. The
sentences are ui_preview.paragraphs' (gutenberg_sentences kept per paragraph).

    python -m tools.k210.book BOOK.txt OUT_DIR [--title T] [--skip 0] [--paragraphs N]
"""
import argparse
from pathlib import Path

from tools.k210.ui_preview import paragraphs


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('book')
    ap.add_argument('out')
    ap.add_argument('--title', default=None)
    ap.add_argument('--skip', type=int, default=0, help='paragraphs to skip first')
    ap.add_argument('--paragraphs', type=int, default=0, help='0: the whole book')
    a = ap.parse_args()
    paras = list(paragraphs(a.book))[a.skip:]
    if a.paragraphs:
        paras = paras[:a.paragraphs]
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    text = f'# {a.title or Path(a.book).stem}\n' + '\n\n'.join('\n'.join(p) for p in paras) + '\n'
    (out / 'BOOK.TXT').write_text(text, encoding='utf-8')
    print(f'{out / "BOOK.TXT"}: {len(paras)} paragraphs, {sum(map(len, paras))} sentences, {len(text.encode())} bytes')


if __name__ == '__main__':
    main()
