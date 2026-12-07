"""The device G2P (glados-k210/g2p: espeak-ng's text -> phoneme core and the frontend around it, on a freestanding
libc) against the host's, on book sentences. Built for the host by g2p/c/build_host.sh and given the device's file set.
Two checks: the core alone (phonemizer's espeak call redirected into it, so only the core differs from stock
phonemizer), and the whole frontend (device: normalized text -> IPA and tokens, vs tools.corpus.frontend.Frontend with
the Hawaiian G2P off, which the device doesn't have). Also writes the SD card's G2P.BIN (--out).

    python -m tools.k210.g2p_check --books BOOK ... [--max 3000] [--out G2P.BIN]
    python -m tools.k210.g2p_check --books BOOK ... --sim DIR [--check]    # g2psim (QEMU): inputs, then its dump
"""
import argparse
import ctypes
import struct
import subprocess
from pathlib import Path

from tools.corpus.frontend import _ascii, load_espeak
from tools.corpus.g2p_context import gutenberg_sentences
from tools.corpus.normalize import normalize

K210 = Path(__file__).resolve().parents[3] / 'glados-k210'
DATA = Path('/usr/share/espeak-ng-data')
VOICE = 'gmw/en-US'
G2P_MAGIC = 0x50324750          # 'PG2P'
HEAP = 1 << 20


ASCII_RANGES = ((0x80, 0x300), (0x2000, 0x20D0))     # unidecode's table on the device; other non-ASCII is dropped


def ascii_table():
    """"ascii": u32 n_ranges, (u32 lo, u32 n) per range, then per range u16 offsets [n + 1] (padded to 4) and the string
    pool (padded to 4): frontend._ascii per character"""
    from unidecode import unidecode
    out = struct.pack('<I', len(ASCII_RANGES)) + b''.join(struct.pack('<II', lo, hi - lo) for lo, hi in ASCII_RANGES)
    for lo, hi in ASCII_RANGES:
        pool, off = b'', [0]
        for c in range(lo, hi):
            s = '\u2014' if c == 0x2014 else unidecode(chr(c))
            assert all(ord(x) < 128 for x in s) or c == 0x2014
            pool += s.encode('ascii', 'ignore') if c != 0x2014 else b''
            off.append(len(pool))
        o = struct.pack(f'<{len(off)}H', *off)
        out += o + b'\0' * (-len(o) % 4) + pool + b'\0' * (-len(pool) % 4)
    return out


def frontend_files():
    from tools.chat.tts import _SYMBOLS
    from tools.corpus.frontend import LETTER_IPA, OVERRIDES, STYLETTS2_SYMBOLS, load_overrides
    assert set(_SYMBOLS[1:]) == STYLETTS2_SYMBOLS and '$' not in STYLETTS2_SYMBOLS
    ovr = load_overrides(OVERRIDES['espeak'])
    assert all(w.isascii() and len(w) < 32 and len(p) <= 48 for w, p in ovr.items()) and len(ovr) <= 128
    assert all(len(p) <= 48 for p in LETTER_IPA.values())
    return {'symbols': ''.join(_SYMBOLS).encode(),
            'letters': ''.join(LETTER_IPA[c] + '\n' for c in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ').encode(),
            'overrides': ''.join(f'{w}\t{p}\n' for w, p in ovr.items()).encode(),
            'ascii': ascii_table()}


# the normalizer's steps, in normalize.normalize(nav=False)'s order: C callback name -> the Python function it ports
COMMON = ['date', 'ordinal', 'time', 'distance', 'money', 'percent']
GENERAL = ['247', '911', 'phone', 'phone7', 'state', 'route', 'iso_date', 'time', 'military', 'at', 'month_abbr', 'unit',
           'frac_unit', 'short_date', 'v', 'version', 'money', 'cent', 'temp', 'mixed', 'fraction', 'range', 'decade',
           'number_sign', 'title', 'suffix', 'latin', 'word_abbr', 'code', 'letters_number', 'roman', 'letter']
PY_NAME = {'date': '_date', 'phone': '_phone', 'phone7': '_phone7', 'iso_date': '_iso_date', 'time': 'time',
           'military': '_military', 'month_abbr': '_month_abbr', 'unit': '_unit', 'frac_unit': '_frac_unit',
           'short_date': '_short_date', 'version': '_version', 'money': '_money', 'temp': '_temp', 'mixed': '_mixed',
           'fraction': '_fraction', 'range': '_range', 'decade': '_decade', 'suffix': '_suffix', 'word_abbr': '_word_abbr',
           'code': '_code', 'letters_number': '_letters_number', 'roman': '_roman', 'distance': '_distance'}


def normalize_files():
    """"normalize" (the steps: kind, name, re.I, pattern, replacement; NUL-separated) and "ntables" ([NAME] then
    key<TAB>value lines), from tools.corpus.normalize / specifics / hawaiian"""
    import re
    from tools.corpus import hawaiian as H, normalize as N, specifics as S
    steps = []
    def step(kind, name, rx, repl='', icase=False):
        if isinstance(rx, re.Pattern):
            rx, icase = rx.pattern, bool(rx.flags & re.I)
        assert '\0' not in rx + repl
        steps.append((kind, name, '1' if icase else '0', rx, repl))
    def passes(lst, names):
        assert len(lst) == len(names), (len(lst), len(names))
        for (rx, fn), name in zip(lst, names):
            want = PY_NAME.get(name, '<lambda>')
            assert getattr(fn, '__name__', None) == want, (name, fn)
            step('P', name, rx)
    okina = (r"(?:(?<=^)|(?<=[\s\-(\"])|(?<=[aeiouāēīōūAEIOUĀĒĪŌŪ]))[" + re.escape(H.OKINA_LOOKALIKES)
             + r"](?=[aeiouāēīōūAEIOUĀĒĪŌŪ])")
    step('L', 'okina', okina, H.OKINA)
    step('L', 'en_dash', re.escape('–'), '-'); step('L', 'ellipsis', re.escape('…'), '...')
    step('L', 'em_dash', r'\s*—\s*', ' — '); step('L', 'amp', r'\s*&\s*', ' and ')
    C = N._COMMON_PASSES
    assert len(C) == 6
    passes(C[:1] + C[3:4], [COMMON[0], COMMON[1]])
    math = [p for p in N._GENERAL_PASSES if isinstance(p[1], str)]
    passes([p for p in N._GENERAL_PASSES if not isinstance(p[1], str)], GENERAL)
    assert N._GENERAL_PASSES[-len(math):] == math
    for rx, repl in math:
        step('L', 'math', rx, repl)
    passes(C[1:3] + C[4:], COMMON[2:])
    step('P', 'decimal', r'\b(\d+)\.(\d+)\b'); step('P', 'year', S.YEAR_RE)
    step('P', 'cardinal', r'\d{1,3}(?:,\d{3})+|\d+'); step('L', 'spaces', r'\s+', ' '); step('X', 'strip', '')
    step('P', 'group1', r'\s+([,.;:!?])'); step('P', 'group1_space', r'([,;:])(?=\S)')
    step('L', 'pua_space', '\uE000', ' '); step('X', 'capitalize', '')
    for name, rx, icase in [('ws_end', r"\s*$", 0), ('ws_end_or_cap', r"\s*$|\s+[A-Z]", 0),
                            ('date_cue', S._DATE_CUE + r"\s+$", 1), ('abbr_next', r"\s*\d|\s*[A-Z]\d", 0),
                            ('abbr_before', r"[A-Z][\w&]*,?\s+$", 0), ('roman_cue', r"\b" + S._ROMAN_CUE + r"\s+$", 0),
                            ('roman_range', r"\b" + S._ROMAN_CUE + r"\s+" + S._ROMAN + r"\s+(?:through|to|and|or|-)\s*$", 0),
                            ('roman_name', r"\b[A-Z][a-z]+\s+$", 0), ('year_cue', S._YEAR_CUE + r"\s+$", 1),
                            ('clause_end', r"\s*(?:$|[,.;:!?)—])", 0), ('lower_noun', r"\s+[a-z]", 0),
                            ('ROUTE_RE', N._ROUTE_RE.pattern, 0)]:
        step('H', name, rx, '', bool(icase))
    assert N._ROUTE_RE.groupindex == {'pre': 1, 'h': 2, 'num': 3, 'let': 4, 'card': 5}
    assert S.TIME_RE.groupindex == {'ap': 3, 'tz': 4} and S.MONEY_RE.groupindex == {'adj': 5} and S.YEAR_RE.groupindex == {'era': 2}
    prog = ''.join('\0'.join(s) + '\0' for s in steps) + '\0'
    tables = {'STATES': N.STATES, 'ROUTE_PREFIX': N.ROUTE_PREFIX, 'DIRECTIONS': N.DIRECTIONS, 'TIMEZONES': S.TIMEZONES,
              'MONTH_ABBR': S.MONTH_ABBR, 'CURRENCY': {k: '|'.join(v) for k, v in S.CURRENCY.items()}, 'SCALE': S.SCALE,
              'UNITS_S': {k: '|'.join(v) for k, v in S.UNITS.items()}, 'UNITS_N': {k: '|'.join(v) for k, v in N.UNITS.items()},
              'FRACTIONS': N.FRACTIONS, 'FRAC_PHRASE': S.FRAC_PHRASE, 'TITLES': S.TITLES, 'WORD_ABBR': S.WORD_ABBR,
              'SUFFIX_SAFE': S.SUFFIX_SAFE, 'BEFORE_NUMBER': dict.fromkeys(S._BEFORE_NUMBER, ''),
              'AFTER_NAME': dict.fromkeys(S._AFTER_NAME, '')}
    assert all(len(t) <= 128 for t in tables.values())
    tab = ''.join(f'[{n}]\n' + ''.join(f'{k}\t{v}\n' for k, v in t.items()) for n, t in tables.items())
    assert '\t' not in ''.join(k + v for t in tables.values() for k, v in t.items())
    return {'normalize': prog.encode(), 'ntables': tab.encode()}


def device_files(data=DATA):
    """name -> bytes: what the device loads. Only phondata's version / sample-rate header is read without audio."""
    f = {n: (data / n).read_bytes() for n in ('phontab', 'phonindex', 'intonations', 'en_dict')}
    f['phondata'] = (data / 'phondata').read_bytes()[:8]
    f[VOICE] = (data / 'lang' / VOICE).read_bytes()
    f.update(frontend_files())
    f.update(normalize_files())
    return f


def write_bin(path, files):
    """G2P.BIN: magic, n, then per file u32 name length, name, u32 size, data, each padded to 8 bytes"""
    pad = lambda b: b + b'\0' * (-len(b) % 8)
    out = struct.pack('<II', G2P_MAGIC, len(files))
    for n, d in files.items():
        out += struct.pack('<I', len(n)) + pad(n.encode()) + struct.pack('<I', len(d)) + pad(d)
    Path(path).write_bytes(out)
    return len(out)


class Core:
    def __init__(self, so='/dev/shm/libg2p_host.so'):
        subprocess.run([str(K210 / 'g2p/c/build_host.sh'), so], check=True, capture_output=True)
        self.lib = lib = ctypes.CDLL(so)
        self.files = device_files()
        self.keep = []
        for n, d in self.files.items():
            nb, db = ctypes.create_string_buffer(n.encode()), ctypes.create_string_buffer(d, len(d))
            self.keep += [nb, db]
            lib.g2p_file(nb, db, ctypes.c_size_t(len(d)))
        self.heap = ctypes.create_string_buffer(HEAP)
        lib.g2p_heap(self.heap, ctypes.c_size_t(HEAP))
        r = lib.g2p_init(VOICE.encode())
        assert r == 0, f'g2p_init {r}'
        lib.g2p_clause.restype = ctypes.c_char_p
        lib.g2p_heap_used.restype = ctypes.c_size_t
        r = lib.g2p_frontend_init()
        assert r == 0, f'g2p_frontend_init {r}'
        self.scratch = ctypes.create_string_buffer(64 << 10)
        r = lib.g2p_normalize_init(self.scratch, ctypes.c_size_t(64 << 10))
        assert r == 0, f'g2p_normalize_init {r}'
        lib.g2p_normalize.restype = ctypes.c_char_p
        lib.g2p_files_clear()                      # as the device does once its staging buffer is reused
        self.calls = 0

    def normalize(self, text):
        """raw text -> normalize(normalize_okina(text)) as the device does it (None: refused)"""
        r = self.lib.g2p_normalize(text.encode())
        return r.decode() if r is not None else None

    def display(self, raw):
        """c/frontend.c g2p_display: the text as the device's screen shows it (ASCII)"""
        self.lib.g2p_display.restype = ctypes.c_char_p
        return self.lib.g2p_display(raw.encode()).decode('ascii')

    def split(self, raw):
        """c/split.c: where to split raw text too long for one line (bytes of UTF-8), or None"""
        k = self.lib.g2p_split(raw.encode())
        return k if k > 0 else None

    def lines(self, raw, max_tok=256):
        """raw sentence -> [(text, tokens)] the device speaks: whole if it fits, else split recursively (as the device's
        reader does)"""
        sp = self.normalize(raw)
        ipa, tok = self.text(sp) if sp is not None else (None, None)
        if tok is not None and len(tok) <= max_tok:
            return [(raw, tok)]
        k = self.split(raw)
        if k is None:
            return []                                   # one unspeakable word: dropped
        b = raw.encode()
        return self.lines(b[:k].decode(), max_tok) + self.lines(b[k:].decode().lstrip(' '), max_tok)

    def text(self, spoken):
        """normalized text -> (IPA, tokens) as the device makes them"""
        tok = (ctypes.c_uint16 * 1024)()
        ipa = ctypes.c_char_p()
        n = self.lib.g2p_text(spoken.encode(), tok, 1024, ctypes.byref(ipa))
        return (ipa.value.decode(), list(tok[:n])) if n >= 0 else (None, None)

    def text_to_phonemes(self, text):
        """phonemizer's EspeakWrapper.text_to_phonemes"""
        self.calls += 1
        p = ctypes.pointer(ctypes.c_char_p(text.encode('utf8')))
        out = []
        while p.contents.value is not None:
            s = self.lib.g2p_clause(p)
            if s:
                out.append(s.decode())
        return ' '.join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--books', nargs='+', required=True)
    ap.add_argument('--max', type=int, default=3000, help='sentences per book')
    ap.add_argument('--out')
    ap.add_argument('--sim', help="g2psim's directory: writes G2P.BIN + TEXT.TXT (with --check: reads its dump.txt)")
    ap.add_argument('--check', action='store_true')
    a = ap.parse_args()
    core = Core()
    sents = []
    for b in a.books:
        s = gutenberg_sentences(b)
        sents += s[::max(1, len(s) // a.max)][:a.max]
    spoken = [_ascii(normalize(s)) for s in sents]
    stock = load_espeak().phonemize(spoken)
    dev = load_espeak()
    dev._espeak.text_to_phonemes = lambda text, tie=False: core.text_to_phonemes(text)
    got = dev.phonemize(spoken)
    bad = [(s, x, y) for s, x, y in zip(spoken, stock, got) if x != y]
    print(f'{len(spoken)} sentences, {len(bad)} differ from stock phonemizer; core called {core.calls} times, '
          f'heap peak {core.lib.g2p_heap_used() / 1024:.0f} KB, files {sum(map(len, core.files.values())) / 1024:.0f} KB')
    for s, x, y in bad[:8]:
        print(' ', s[:100]); print('   stock ', x[:120]); print('   device', y[:120])
    # the whole frontend: raw text -> Frontend (Hawaiian off) vs the device's normalize -> frontend
    from tools.chat.tts import TOKEN
    from tools.corpus.frontend import Frontend
    from tools.corpus.hawaiian import normalize_okina
    fe = Frontend(alphabet='espeak')
    fe.hawaiian.ipa = lambda w: None
    ref = fe.batch(sents)
    bad, long = [], 0
    for s, r in zip(sents, ref):
        sp = core.normalize(s)                         # the device's normalizer, then its frontend
        ipa, tok = core.text(sp) if sp is not None else (None, None)
        if ipa is None:
            long += 1; continue
        if ipa != r or tok != [0] + [TOKEN[c] for c in r if c in TOKEN]:
            bad.append((s, r, ipa))
    print(f'frontend: {len(sents)} sentences, {len(bad)} differ (IPA or tokens), {long} refused as too long '
          f'(over 1024 characters at some stage)')
    for s, x, y in bad[:8]:
        k = next((i for i, (a, b) in enumerate(zip(x, y)) if a != b), min(len(x), len(y)))
        print(f'  {s[:80]}... ({len(s)} chars; IPA {len(x)} vs {len(y)}, first difference at {k})')
        print('   host  ', x[max(0, k - 40):k + 60]); print('   device', y[max(0, k - 40):k + 60])
    if a.out:
        print(f'{a.out}: {write_bin(a.out, core.files)} bytes')
    if a.sim:
        sim = Path(a.sim); sim.mkdir(parents=True, exist_ok=True)
        lines = sents                                      # raw: g2psim normalizes too
        keep = [i for i, l in enumerate(lines) if '\n' not in l and l]
        if not a.check:
            write_bin(sim / 'G2P.BIN', core.files)
            (sim / 'TEXT.TXT').write_text(''.join(lines[i] + '\n' for i in keep), encoding='utf-8')
            print(f'{sim}: G2P.BIN, TEXT.TXT ({len(keep)} lines)')
            return
        dump = {}
        for l in (sim / 'dump.txt').read_text(encoding='utf-8').splitlines():
            if l.startswith('L '):
                f = l[2:].split('\t')
                dump[int(f[0])] = None if f[1] == 'LONG' else (f[1], [int(f[2][k:k + 2], 16) for k in range(0, len(f[2]), 2)])
            elif not l.startswith('L'):
                print('  qemu:', l)
        bad = n_long = 0
        for k, i in enumerate(keep):
            d = dump.get(k)
            if d is None:
                n_long += k in dump; bad += k not in dump; continue
            r = ref[i]
            if d[0] != r or d[1] != [0] + [TOKEN[c] for c in r if c in TOKEN]:
                bad += 1
                if bad <= 5:
                    print('  ', sents[i][:80], '\n     host  ', r[:110], '\n     qemu  ', d[0][:110])
        print(f'g2psim: {len(keep)} lines, {bad} differ from the host frontend (or missing), {n_long} refused as too long')


if __name__ == '__main__':
    main()
