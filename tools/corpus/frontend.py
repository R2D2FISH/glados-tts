"""Text -> phoneme frontend shared by the teacher render and the students.

normalize (nav-aware) -> split into Hawaiian / override / English runs -> Hawaiian
G2P and pronunciation overrides for the former, a phonemizer for the latter ->
filter to the model's symbol set.

Two alphabets:

espeak  (default) espeak-ng en-us via `phonemizer`, with stress marks, exactly what
        the StyleTTS2 teacher was fine-tuned on (tools/teacher/prep_styletts2.py):
        punctuation split off as its own token ("ɡˈʊd ."). The teacher renders from
        it directly and the students train on it verbatim.
dp      the repo's DeepPhonemizer (CMUdict IPA, no stress marks), the alphabet of
        the old ForwardTacotron (utils.text.symbols). Kept until deep-phonemizer is
        retrained on espeak-style IPA for unseen words.
"""
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from unidecode import unidecode

from tools.corpus.hawaiian import HawaiianClassifier, OKINA, load_lexicon, normalize_okina
from tools.corpus.normalize import LETTER, normalize

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

DATA = Path(__file__).parent / 'data'
_TOKEN = re.compile(r"[A-Za-z](?=" + LETTER + r")|[A-Za-zÀ-ɏ" + OKINA + r"]+")
# letter names, for letters the normalizer marked as spelled (espeak reads a lone
# "A" as the article); as phonemizer's espeak en-us writes them
LETTER_IPA = dict(zip('ABCDEFGHIJKLMNOPQRSTUVWXYZ', [
    'ˈeɪ', 'bˈiː', 'sˈiː', 'dˈiː', 'ˈiː', 'ˈɛf', 'dʒˈiː', 'ˈeɪtʃ', 'ˈaɪ', 'dʒˈeɪ', 'kˈeɪ', 'ˈɛl', 'ˈɛm',
    'ˈɛn', 'ˈoʊ', 'pˈiː', 'kjˈuː', 'ˈɑːɹ', 'ˈɛs', 'tˈiː', 'jˈuː', 'vˈiː', 'dˈʌbəljuː', 'ˈɛks', 'wˈaɪ', 'zˈiː']))
OVERRIDES = {'espeak': DATA / 'pronunciations_espeak.tsv', 'dp': DATA / 'pronunciations.tsv'}

# StyleTTS2's text_utils.py symbol table (minus the pad), which the teacher's
# TextCleaner silently drops anything outside of.
STYLETTS2_SYMBOLS = set(
    ';:,.!?¡¿—…"«»“” ' + 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz'
    + "ɑɐɒæɓʙβɔɕçɗɖðʤəɘɚɛɜɝɞɟʄɡɠɢʛɦɧħɥʜɨɪʝɭɬɫɮʟɱɯɰŋɳɲɴøɵɸθœɶʘɹɺɾɻʀʁɽʂʃʈʧʉʊʋⱱʌɣɤʍχʎʏʑʐʒʔʡʕʢǀǁǂǃ"
    + "ˈˌːˑʼʴʰʱʲʷˠˤ˞↓↑→↗↘'̩'ᵻ")
STRESS = 'ˈˌ'


def load_phonemizer(checkpoint: Path):
    import torch
    import dp.preprocessing.text as dpt
    from dp.phonemizer import Phonemizer
    # torch>=2.6 defaults to weights_only=True; allowlist just the classes this
    # checkpoint pickles instead of turning safety off.
    if hasattr(torch.serialization, 'add_safe_globals'):
        torch.serialization.add_safe_globals([dpt.Preprocessor, dpt.LanguageTokenizer, dpt.SequenceTokenizer])
    return Phonemizer.from_checkpoint(str(checkpoint))


def load_espeak():
    import phonemizer
    return phonemizer.backend.EspeakBackend(language='en-us', preserve_punctuation=True, with_stress=True)


def load_overrides(path: Path) -> Dict[str, str]:
    """word<TAB>ipa, in the frontend's alphabet (see tools.corpus.hawaiian)."""
    out = {}
    if path.exists():
        for line in open(path, encoding='utf-8'):
            line = line.split('#', 1)[0].rstrip()
            if '\t' in line:
                word, ipa = line.split('\t', 1)
                out[word.strip().lower()] = ipa.strip()
    return out


# A made-up word espeak reads the same way everywhere (zˈɑːɹvɑːks), standing in for
# Hawaiian names and overrides so the rest of the sentence is phonemized in context.
STAND_IN = 'Zarvox'
STAND_IN_IPA = re.compile(r'z[ˈˌ]?ɑːɹv[ˈˌ]?ɑːks')


def _ascii(text: str) -> str:
    """unidecode, except em dashes (it would make them --, which espeak drops)."""
    return '—'.join(unidecode(p) for p in text.split('—'))


def count_phones(ipa: str) -> int:
    """Length used for duration estimates: stress marks take no time."""
    return sum(c not in STRESS for c in ipa)


class Frontend:
    def __init__(self, alphabet: str = 'espeak', lexicons: Sequence[Path] = (),
                 phonemizer_ckpt: Path = REPO / 'models' / 'en_us_cmudict_ipa_forward.pt', phonemizer=None):
        """lexicons: Hawaiian word lists (e.g. each Hawaiian region's
        hawaiian_lexicon.tsv); the bundled seed list is always included."""
        if alphabet not in OVERRIDES:
            raise ValueError(f'unknown alphabet {alphabet!r}')
        self.alphabet = alphabet
        # the deep-phonemizer's dictionary doubles as the English vocabulary that
        # keeps CV-shaped English words (Pewaukee, Kalamazoo) out of the Hawaiian G2P
        self.dp = phonemizer or load_phonemizer(phonemizer_ckpt)
        self.espeak = load_espeak() if alphabet == 'espeak' else None
        english = self.dp.lang_phoneme_dict.get('en_us', {}).keys()
        seed = load_lexicon(DATA / 'hawaiian_seed.txt')
        words: List[str] = list(seed)
        for path in lexicons:
            if Path(path).exists():
                words += load_lexicon(path)
        self.hawaiian = HawaiianClassifier(words, english, trusted=seed, alphabet=alphabet)
        self.overrides = load_overrides(OVERRIDES[alphabet])
        if alphabet == 'espeak':
            self.symbols = STYLETTS2_SYMBOLS
        else:
            from utils.text.symbols import phonemes_set
            self.symbols = set(phonemes_set)

    def segments(self, text: str):
        """Yield (is_override, chunk) runs over normalized text: Hawaiian words and
        pronunciation overrides come back as IPA, everything else as text."""
        pos, buf = 0, []
        for m in _TOKEN.finditer(text):
            if text[m.end():m.end() + 1] == LETTER:
                ipa = LETTER_IPA[m.group(0).upper()] if self.alphabet == 'espeak' else None
                if ipa is None:
                    continue
                buf.append((False, text[pos:m.start()]))
                buf.append((True, ipa))
                pos = m.end() + 1
                continue
            ipa = self.overrides.get(m.group(0).lower()) or self.hawaiian.ipa(m.group(0))
            if ipa is None:
                continue
            buf.append((False, text[pos:m.start()]))
            buf.append((True, ipa))
            pos = m.end()
        buf.append((False, text[pos:]))
        return [(h, c) for h, c in buf if c]

    def _english(self, chunks: List[str]) -> List[str]:
        if not chunks:
            return []
        if self.espeak is None:
            return self.dp(chunks, lang='en_us', batch_size=64)
        # phonemizer drops empty strings from a batch (shifting everything after them),
        # so only send chunks with letters; punctuation-only chunks pass through as-is
        idx = [i for i, c in enumerate(chunks) if re.search(r'[A-Za-z]', c)]
        out = list(chunks)
        for i, p in zip(idx, self.espeak.phonemize([chunks[i] for i in idx])):
            out[i] = p
        return out

    def _whole_sentences(self, segs) -> List[Optional[str]]:
        """espeak each sentence whole, with STAND_IN where the Hawaiian/override IPA
        goes, then swap the IPA in. Phonemizing the English between those words as
        separate chunks makes espeak treat each chunk end as a sentence end: "turn
        left onto | Kalanianaʻole" got a fully stressed ˈɑːntʊ (heard as a hesitation
        in "on-to") and "to" became tuː. None where the stand-ins don't come back
        one for one; those sentences use the chunked path."""
        texts = [''.join(STAND_IN if is_ipa else c for is_ipa, c in s) for s in segs]
        idx = [i for i, t in enumerate(texts) if re.search(r'[A-Za-z]', t)]
        out: List[Optional[str]] = [None] * len(segs)
        for i, ps in zip(idx, self.espeak.phonemize([_ascii(texts[i]) for i in idx])):
            ipas = [c for is_ipa, c in segs[i] if is_ipa]
            if len(STAND_IN_IPA.findall(ps)) == len(ipas):
                it = iter(ipas)
                out[i] = STAND_IN_IPA.sub(lambda m: next(it), ps)
        return out

    def __call__(self, text: str, nav: bool = False) -> str:
        return self.batch([text], nav=nav)[0]

    def batch(self, texts: Sequence[str], nav: bool = False) -> List[str]:
        spoken = [normalize(normalize_okina(t), nav=nav) for t in texts]
        if self.alphabet == 'dp':
            spoken = [t.replace(' — ', ', ').replace(LETTER, '') for t in spoken]
        segs = [self.segments(t) for t in spoken]
        whole = self._whole_sentences(segs) if self.espeak is not None else [None] * len(segs)
        # unidecode would turn — into --, which espeak reads as nothing
        english = [_ascii(c).strip() for s, w in zip(segs, whole) if w is None for h, c in s if not h]
        phon = iter(self._english(english))
        out = []
        for s, w in zip(segs, whole):
            parts = [w] if w is not None else []
            if w is not None:
                s = []
            for is_ipa, chunk in s:
                if is_ipa:
                    parts.append(chunk)
                else:
                    # the phonemizers trim edges; put the word breaks back
                    ipa = next(phon).strip()
                    lead = ' ' if chunk[:1].isspace() else ''
                    trail = ' ' if chunk[-1:].isspace() else ''
                    parts.append(lead + ipa + trail)
            ipa = ''.join(c for c in ''.join(parts) if c in self.symbols)
            ipa = re.sub(r'\s+', ' ', ipa).strip()
            ipa = re.sub(r'\s+([,.;:!?])', r'\1', ipa)
            if ipa and ipa[-1] not in '.?!':
                ipa += '.'
            if self.alphabet == 'espeak':
                # the fine-tuning lists were tokenized with nltk: punctuation is its own word
                ipa = re.sub(r'\s*([,.;:!?—…"])\s*', r' \1 ', ipa)
                ipa = re.sub(r'\s+', ' ', ipa).strip()
            out.append(ipa)
        return out

    def spoken(self, text: str, nav: bool = False) -> str:
        return normalize(normalize_okina(text), nav=nav).replace(LETTER, '')
