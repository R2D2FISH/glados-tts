"""Rule-based Hawaiian G2P that emits the same IPA alphabet the GLaDOS
phonemizer (en_us_cmudict_ipa_forward) produces, so student and teacher models
need no new symbols.

Two registers, chosen per word from the spelling:

* strict  - the word carries an ʻokina or kahakō, so the writer cared about
            Hawaiian orthography: glottal stops, long vowels, native stress.
* local   - unmarked spelling ("Kalakaua"): Hawaiʻi English. Pure vowels and
            Hawaiian stress (never mainland "KAL-a-kow-a"), but no glottal
            stops and no vowel length, since the spelling doesn't say where
            they go.

Stress follows Pukui & Elbert / Schütz: long vowels and diphthongs are heavy
syllables; feet are built right to left as (H) or (L L), the head of each foot
is stressed, the rightmost foot carries primary stress, and a stray light
syllable stays unstressed. That gets Kalākaua, Kalanianaʻole, Waikīkī,
Kāneʻohe and friends right without a dictionary.

The vowel/consonant realisations live in PHONES so they can be tuned by ear.
"""
import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, List, Optional

OKINA = 'ʻ'
# Characters people type instead of the ʻokina. Only converted when they sit
# where an ʻokina can (word-initial or between vowels, before a vowel).
OKINA_LOOKALIKES = "'‘’`ʼʽ´"
MACRONS = {'ā': 'a', 'ē': 'e', 'ī': 'i', 'ō': 'o', 'ū': 'u'}
CONSONANTS = set('hklmnpw') | {OKINA}
VOWELS = set('aeiou')
DIPHTHONGS = {'ai', 'ae', 'ao', 'au', 'ei', 'eu', 'oi', 'ou', 'iu'}

# Realisations, restricted to symbols the CMUdict phonemizer actually emits:
#   ɪ ə ː n t l s r k d i m ɝ z ɛ ʊ ɑ æ b p o a g f ʃ e ɔ v ŋ u h w ʌ ʒ j θ ð
# It emits no stress marks and no ʔ, so the GLaDOS model never learned them.
# Stress is therefore carried the way the dictionary carries it, by vowel
# length and quality (honolulu -> hɑːnəluːluː), and the ʻokina the way the
# dictionary writes a glottal onset, as a word break (uh-oh -> ʌ oʊ).
# Keys: vowel -> (primary stress, other stressed, unstressed); long vowels;
# diphthongs; okina.
PHONES = {
    'strict': {
        'vowel': {'a': ('ɑː', 'ɑ', 'ə'), 'e': ('ɛ', 'ɛ', 'ɛ'), 'i': ('iː', 'i', 'i'),
                  'o': ('oʊ', 'oʊ', 'oʊ'), 'u': ('uː', 'u', 'u')},
        'long': {'a': 'ɑː', 'e': 'eɪ', 'i': 'iː', 'o': 'oʊ', 'u': 'uː'},
        'diphthong': {'ai': 'aɪ', 'ae': 'aɪ', 'ao': 'aʊ', 'au': 'aʊ', 'ei': 'eɪ',
                      'eu': 'ɛu', 'oi': 'ɔɪ', 'ou': 'oʊ', 'iu': 'ju'},
        'okina': ' ',
    },
    # Hawaiʻi English: full vowels everywhere (no mainland schwa), Hawaiian
    # stress, no glottal stops or vowel length.
    'local': {
        'vowel': {'a': ('ɑː', 'ɑ', 'ɑ'), 'e': ('ɛ', 'ɛ', 'ɛ'), 'i': ('iː', 'i', 'i'),
                  'o': ('oʊ', 'oʊ', 'oʊ'), 'u': ('uː', 'u', 'u')},
        'long': {'a': 'ɑ', 'e': 'ɛ', 'i': 'i', 'o': 'oʊ', 'u': 'u'},
        'diphthong': {'ai': 'aɪ', 'ae': 'aɪ', 'ao': 'aʊ', 'au': 'aʊ', 'ei': 'eɪ',
                      'eu': 'ɛu', 'oi': 'ɔɪ', 'ou': 'oʊ', 'iu': 'ju'},
        'okina': '',
    },
}
PRIMARY, SECONDARY = 'ˈ', 'ˌ'          # emitted only in the espeak alphabet

# espeak-ng style, for the StyleTTS2 teacher (and PL-BERT), which were trained on
# `phonemizer` espeak en-us output: stress marks right before the vowel (həlˈoʊ),
# ʔ for a glottal stop (bˈʌʔn̩). en-us espeak never writes a bare ɑ or u, only ɑː
# and uː, so those are used everywhere; unstressed a reduces to ə (strict) or
# espeak's ɐ (Hawaiʻi English, as in ɐɡˈɛn).
PHONES_ESPEAK = {
    'strict': {
        # stressed e is English "ay" (ka-MAY-ha-MAY-ha, ʻAi-AY-a); as ɛ it was rushed
        'vowel': {'a': ('ɑː', 'ɑː', 'ə'), 'e': ('eɪ', 'eɪ', 'ɛ'), 'i': ('iː', 'iː', 'i'),
                  'o': ('oʊ', 'oʊ', 'oʊ'), 'u': ('uː', 'uː', 'uː')},
        'long': {'a': 'ɑː', 'e': 'eɪ', 'i': 'iː', 'o': 'oʊ', 'u': 'uː'},
        'diphthong': {'ai': 'aɪ', 'ae': 'aɪ', 'ao': 'aʊ', 'au': 'aʊ', 'ei': 'eɪ',
                      'eu': 'ɛuː', 'oi': 'ɔɪ', 'ou': 'oʊ', 'iu': 'juː'},
        # a word break, not ʔ: in en-us espeak ʔ is almost only a glottalized t
        # (bˈʌʔn̩), so the teacher reads it as one ("Kalanianatole"). English speakers
        # glottalize a vowel-initial word by themselves, which is the ʻokina.
        'okina': ' ',
        'hiatus': '',       # between vowels with no consonant or ʻokina (ʻA-i-e-a)
    },
    'local': {
        'vowel': {'a': ('ɑː', 'ɑː', 'ɐ'), 'e': ('eɪ', 'eɪ', 'ɛ'), 'i': ('iː', 'iː', 'i'),
                  'o': ('oʊ', 'oʊ', 'oʊ'), 'u': ('uː', 'uː', 'uː')},
        'long': {'a': 'ɑː', 'e': 'ɛ', 'i': 'iː', 'o': 'oʊ', 'u': 'uː'},
        'diphthong': {'ai': 'aɪ', 'ae': 'aɪ', 'ao': 'aʊ', 'au': 'aʊ', 'ei': 'eɪ',
                      'eu': 'ɛuː', 'oi': 'ɔɪ', 'ou': 'oʊ', 'iu': 'juː'},
        # the marked form's ʻokina, read the same way: without it Kalanianaole is plain wrong
        'okina': ' ',
        'hiatus': '',
    },
}
ALPHABETS = {'dp': PHONES, 'espeak': PHONES_ESPEAK}
# espeak marks secondary stress sparingly; True writes ˌ on every non-final foot head
ESPEAK_SECONDARY = True
# Tunable by ear (see corpus/hawaiian_review/); the defaults are the current picks.
ESPEAK_OPTS = {
    'flat_min_syllables': 5,      # words this long with a reduplicated ending (Kamehameha:
                                  # ...meha.meha) get no primary stress, only ˌ; Kalanianaʻole
                                  # and Kapiʻolani keep theirs
    'e_ay_secondary': False,      # e under secondary stress as ɛ ("eh"); True: eɪ like primary
    'full_after_okina': False,    # a vowel right after an ʻokina keeps its full quality (Kaʻaʻawa)
    'final_a': None,              # unstressed word-final a, e.g. 'ɐ' (None: the table's)
}


@dataclass
class Syllable:
    onset: str          # '', a consonant, or OKINA
    nucleus: str        # one vowel or a diphthong, macrons stripped
    long: bool          # long vowel (kahakō) or long-first diphthong
    stress: str = ''    # '', PRIMARY or SECONDARY

    @property
    def heavy(self) -> bool:
        return self.long or len(self.nucleus) == 2


def normalize_okina(text: str) -> str:
    """Canonicalise ʻokina lookalikes and decomposed macrons in running text."""
    text = unicodedata.normalize('NFC', text)
    pattern = r"(?:(?<=^)|(?<=[\s\-(\"])|(?<=[aeiouāēīōūAEIOUĀĒĪŌŪ]))[" + re.escape(OKINA_LOOKALIKES) + r"](?=[aeiouāēīōūAEIOUĀĒĪŌŪ])"
    return re.sub(pattern, OKINA, text)


_UNMACRON = {**MACRONS, **{k.upper(): v.upper() for k, v in MACRONS.items()}}


def strip_marks(word: str) -> str:
    return ''.join(_UNMACRON.get(c, c) for c in word).replace(OKINA, '')


def is_marked(word: str) -> bool:
    return OKINA in word or any(c.lower() in MACRONS for c in word)


def syllabify(word: str) -> Optional[List[Syllable]]:
    """Split a Hawaiian word into (C)V syllables with diphthongs merged.
    Returns None if the word isn't a possible Hawaiian word."""
    w = unicodedata.normalize('NFC', word.lower())
    sylls: List[Syllable] = []
    i, onset = 0, ''
    while i < len(w):
        c = w[i]
        if c in CONSONANTS:
            if onset:                     # two consonants in a row
                return None
            onset = c
            i += 1
            continue
        base = MACRONS.get(c, c)
        if base not in VOWELS:
            return None
        long = c in MACRONS
        nxt = w[i + 1] if i + 1 < len(w) else ''
        # Short diphthong: two vowels, no consonant between, second one short.
        # A long first vowel also makes a (long) diphthong: āi, āu, ēi, ōu.
        if nxt in VOWELS and base + nxt in DIPHTHONGS:
            sylls.append(Syllable(onset, base + nxt, long))
            i += 2
        else:
            sylls.append(Syllable(onset, base, long))
            i += 1
        onset = ''
    if onset or not sylls:                # word-final consonant
        return None
    return sylls


def assign_stress(sylls: List[Syllable]) -> None:
    feet = []
    i = len(sylls) - 1
    while i >= 0:
        if sylls[i].heavy:
            feet.append(i)
            i -= 1
        elif i >= 1 and not sylls[i - 1].heavy:
            feet.append(i - 1)
            i -= 2
        else:
            i -= 1                         # stray light syllable
    for n, head in enumerate(feet):
        sylls[head].stress = PRIMARY if n == 0 else SECONDARY


def load_pronunciation_tables(paths) -> dict:
    """Dictionary pronunciation tables (TSV with headword, syllables, stress, long
    columns; see tools/corpus/g2p_data.py). Keys are the lowercased headword,
    marked and bare; values are lists of (stress, long) variants, best table
    first. Old sources print no kahakō, so homographs (ala "path" vs alā) share a
    key; _apply_table picks among them. Only entries with stress are kept."""
    import csv
    table = {}
    for path in paths:
        with open(path, encoding='utf-8') as f:
            for r in csv.DictReader(f, delimiter='\t', quoting=csv.QUOTE_NONE):
                stress = (r.get('stress') or '').strip()
                head = normalize_okina(unicodedata.normalize('NFC', (r.get('headword') or '').strip())).lower()
                if not head or not stress or not stress.isdigit():
                    continue
                entry = (stress, (r.get('long') or '').strip())
                for key in (head, strip_marks(head)):
                    if entry not in table.setdefault(key, []):
                        table[key].append(entry)
    return table


TABLES_FILE = 'corpus_work/hawaiian_dict_tables'


def table_paths() -> List[str]:
    """Dictionary tables, best source first: $HAWAIIAN_DICT_TABLES (colon-separated),
    else one path per line in corpus_work/hawaiian_dict_tables. Both live outside
    git: some sources are copyrighted, for local use only."""
    import os
    raw = os.environ.get('HAWAIIAN_DICT_TABLES')
    if raw is None and os.path.exists(TABLES_FILE):
        raw = ':'.join(l.strip() for l in open(TABLES_FILE, encoding='utf-8') if l.strip() and not l.startswith('#'))
    return [os.path.expanduser(p) for p in (raw or '').split(':') if p and os.path.exists(os.path.expanduser(p))]


def default_tables() -> dict:
    import os
    paths = table_paths()
    return load_pronunciation_tables([os.path.expanduser(p) for p in paths]) if paths else {}


def _per_syllable(stress: str, sylls: List[Syllable]) -> Optional[str]:
    if len(stress) == len(sylls):
        return stress
    if len(stress) != sum(len(x.nucleus) for x in sylls):
        return None
    per, i = [], 0
    for x in sylls:
        ds = stress[i:i + len(x.nucleus)]
        per.append('1' if '1' in ds else '2' if '2' in ds else '0')
        i += len(x.nucleus)
    return ''.join(per)


def _apply_table(word: str, sylls: List[Syllable], table: dict) -> None:
    """Take stress (and length, where marked) from a dictionary entry whose
    syllable count matches ours."""
    variants = table.get(word.lower()) or table.get(strip_marks(word).lower())
    if not variants:
        return
    if len(variants) > 1:
        # a homograph: take the variant whose main stress agrees with the rules
        rule_main = next((k for k, x in enumerate(sylls) if x.stress == PRIMARY), None)
        def main(st):
            per = _per_syllable(st, sylls)
            return per.rfind('1') if per else None
        variants = [v for v in variants if main(v[0]) == rule_main] or variants[:1]
    stress, long = variants[0]
    if len(stress) != len(sylls):
        # some sources (Parker 1922) give one digit per vowel, splitting our
        # diphthongs (ai -> a.i): a syllable is stressed if any of its vowels is
        stress, long = _per_syllable(stress, sylls), ''
        if stress is None:
            return
    # sources that mark only one kind of accent: the last one is primary, as in
    # Hawaiian stress (rightmost foot), the earlier ones secondary
    last = stress.rfind('1')
    for k, (x, d) in enumerate(zip(sylls, stress)):
        x.stress = PRIMARY if (d == '1' and k == last) else SECONDARY if d in '12' and d != '0' else ''
    if long and len(long) == len(sylls) and not is_marked(word):
        for x, d in zip(sylls, long):
            x.long = x.long or d == '1'


def to_ipa(word: str, register: Optional[str] = None, show_stress: bool = False,
           alphabet: str = 'dp', table: Optional[dict] = None) -> Optional[str]:
    """IPA for one Hawaiian word. None if the word isn't Hawaiian-shaped.
    alphabet 'dp': the deep-phonemizer's (no stress marks; show_stress=True adds
    them for debugging only, since that model has never seen them). 'espeak':
    espeak-ng style for the StyleTTS2 teacher, always with stress marks."""
    word = normalize_okina(word)
    if register is None:
        register = 'strict' if is_marked(word) else 'local'
    sylls = syllabify(word)
    if sylls is None:
        return None
    assign_stress(sylls)
    if table:
        _apply_table(word, sylls, table)
    opts = ESPEAK_OPTS if alphabet == 'espeak' else {}
    key = [(x.onset, x.nucleus) for x in sylls]
    if (opts.get('flat_min_syllables') and len(sylls) >= opts['flat_min_syllables']
            and key[-4:-2] == key[-2:]):
        for x in sylls:
            if x.stress == PRIMARY:
                x.stress = SECONDARY
    ph = ALPHABETS[alphabet][register]
    show_stress = show_stress or alphabet == 'espeak'
    out = []
    prev_vowel = ''
    for n, s in enumerate(sylls):
        if s.onset == OKINA:
            if n:                          # word-initial ʻokina needs no break
                same = sylls[n - 1].nucleus[-1] == s.nucleus[0]     # Nuʻuanu, Keʻe, Kaʻa
                out.append(ph.get('okina_same', ph['okina']) if same else ph['okina'])
        elif not s.onset and n:
            out.append(ph.get('hiatus', ''))
        elif s.onset == 'w':
            # strict: [v] after i/e, [w] after u/o; after a, [v] before a plain a
            # (Kaʻaʻawa "ka-a-a-va"), else [w] (Hawaiʻi, Kawaihae)
            v = prev_vowel in ('i', 'e') or (prev_vowel == 'a' and s.nucleus == 'a')    # not Hawaiʻi
            out.append('v' if register == 'strict' and v else 'w')
        else:
            out.append(s.onset)
        if show_stress and (s.stress != SECONDARY or alphabet != 'espeak' or ESPEAK_SECONDARY):
            out.append(s.stress)
        if len(s.nucleus) == 2:
            out.append(ph['diphthong'][s.nucleus])
        elif s.long:
            out.append(ph['long'][s.nucleus])
        else:
            primary, other, unstressed = ph['vowel'][s.nucleus]
            if s.nucleus == 'e' and s.stress == SECONDARY and opts and not opts.get('e_ay_secondary', True):
                other = 'ɛ'
            if not s.stress and opts.get('full_after_okina') and s.onset == OKINA:
                unstressed = other
            if not s.stress and opts.get('final_a') and s.nucleus == 'a' and n == len(sylls) - 1:
                unstressed = opts['final_a']
            out.append(primary if s.stress == PRIMARY else other if s.stress else unstressed)
        prev_vowel = s.nucleus[-1]
    return ''.join(out).strip()


class HawaiianClassifier:
    """Decides, per token, whether to use the Hawaiian G2P and in which register.

    marked spelling                                  -> strict
    in the lexicon, and either not an English word
      or known from a marked spelling / the seed list -> local
    otherwise                                        -> English (phonemizer)

    Shape alone is not enough: Pewaukee, Kalamazoo and Dutch "Nieuwe" are all
    CV-shaped. The lexicon (harvested from Hawaiʻi street names) is what says a
    word is Hawaiian. min_unknown_syllables re-enables a shape-only fallback
    for text known to be about Hawaiʻi.

    `lexicon` entries may carry marks (Kalanianaʻole). An unmarked token whose
    marked spelling is known is still read in the local register, but with the
    syllable breaks and stress of the marked form: a local speaker who sees
    "Kalanianaole" doesn't turn the a-o into a diphthong, they just soften the
    glottal stop.
    """

    def __init__(self, lexicon: Iterable[str] = (), english_vocab: Iterable[str] = (),
                 min_unknown_syllables: Optional[int] = None, trusted: Iterable[str] = (),
                 alphabet: str = 'dp', table: Optional[dict] = None):
        self.alphabet = alphabet
        self.table = default_tables() if table is None else table
        self.marked_forms = {}
        self.trusted = {strip_marks(normalize_okina(w)).lower() for w in trusted}
        for w in lexicon:
            w = normalize_okina(w)
            bare = strip_marks(w).lower()
            if is_marked(w):
                self.trusted.add(bare)
            if is_marked(w) or bare not in self.marked_forms:
                self.marked_forms[bare] = w.lower()
        self.english = {w.lower() for w in english_vocab}
        self.min_unknown_syllables = min_unknown_syllables

    def register(self, token: str) -> Optional[str]:
        token = normalize_okina(token)
        if syllabify(token) is None:
            return None
        if is_marked(token):
            return 'strict'
        bare = token.lower()
        if bare in self.marked_forms and (bare in self.trusted or bare not in self.english):
            # a known marked spelling (Kalanianaʻole) is read exactly as marked; the
            # Hawaiʻi English reading of the bare form sounded wrong
            return 'strict' if is_marked(self.marked_forms[bare]) else 'local'
        if bare in self.english or not self.min_unknown_syllables:
            return None
        return 'local' if len(syllabify(token)) >= self.min_unknown_syllables else None

    def ipa(self, token: str) -> Optional[str]:
        reg = self.register(token)
        if reg is None:
            return None
        token = normalize_okina(token)
        if not is_marked(token):
            token = self.marked_forms.get(token.lower(), token)
        return to_ipa(token, reg, alphabet=self.alphabet, table=self.table)


def load_lexicon(path) -> List[str]:
    words = []
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.split('#', 1)[0].strip()
            if line:
                words.append(line.split('\t')[0])
    return words
