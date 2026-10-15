"""Per-token duration shaping for the StyleTTS2 teacher around Hawaiian names.

The teacher rushes into Hawaiian words (and slows on the word before them), since
it learned English rhythm from 1.5 h of GLaDOS. Picked by ear on the review pages:
Hawaiian words x1.15, the word before x0.9 ("D"), the gap after x0.6, and the
vowel after an ʻokina x1.7 (Nuʻuanu). Everything here is a duration
multiplier over the phoneme string, passed as StyleTTS2Teacher(token_scale=...).
"""
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np

from tools.corpus.hawaiian import syllabify


@dataclass
class Shape:
    haw: float = 1.15               # Hawaiian words
    prev: float = 0.9               # the word right before one
    after: float = 0.6              # the word boundary right after one (smaller = shorter gap)
    vowel_after_break: float = 1.7  # vowel after an in-word break (ʻokina), e.g. Nuʻuanu
    min_syllables: int = 0          # only scale words with at least this many syllables


def hawaiian_spans(fe, text: str, phonemes: str, nav: bool = True) -> List[Tuple[int, int, int]]:
    """(start, end, syllables) of each Hawaiian word's IPA inside the phoneme string."""
    out, pos = [], 0
    for tok in re.finditer(r"[A-Za-zÀ-ɏʻ]+", fe.spoken(text, nav)):
        word = tok.group(0)
        if word.lower() in fe.overrides:
            continue
        ipa = fe.hawaiian.ipa(word)
        if ipa:
            i = phonemes.find(ipa, pos)
            if i >= 0:
                out.append((i, i + len(ipa), len(syllabify(word) or [])))
                pos = i + len(ipa)
    return out


def token_scale(phonemes: str, spans, shape: Optional[Shape] = None) -> Optional[np.ndarray]:
    shape = shape or Shape()
    spans = [(a, b) for a, b, n in spans if n >= shape.min_syllables]
    if not spans:
        return None
    s = np.ones(len(phonemes), np.float32)
    for a, b in spans:
        s[a:b] = shape.haw
        for k in range(a, b):
            if phonemes[k] == ' ':
                s[k + 1:k + 4] *= shape.vowel_after_break
        if a > 0 and phonemes[a - 1] == ' ':
            j = phonemes.rfind(' ', 0, a - 1) + 1
            s[j:a - 1] *= shape.prev
        if b < len(phonemes) and phonemes[b] == ' ':
            s[b] = shape.after
    return s
