"""Incremental parsing of the tagged LLM stream (protocol.py) into spoken lines and silent thoughts.

Tokens arrive in arbitrary pieces ('<sa', 'y>Oh. Yo', "u're"), so the parser buffers only what could still be the
start of a tag and emits as soon as it can:
    ('say', line)       spoken text for one TTS call, cleaned
    ('think', text)     a finished <think> block
    ('look', '')        a <look/> outside any block: the model asks to see (session.py captures a frame)
A <say> block is sent at a sentence end once the pending text has MIN_WORDS words, else at the block's end: the TTS
commits one delivery per call, so "Oh. You're back." is one call, while a long block still starts speaking early.
Anything outside a known block, unclosed at the end, or inside an unknown tag is silent: never speak what wasn't
clearly inside <say>. A '<' that can't be a tag is literal text.
"""
import re

TAGS = ('say', 'think')
MIN_WORDS = 6
_SENT_END = re.compile(r'([.!?…]+["”’)]?)(\s+|$)')
_TAG = re.compile(r'</?[a-zA-Z][a-zA-Z0-9_-]*(\s[^<>]*)?/?>')
_TAG_PREFIX = re.compile(r'</?([a-zA-Z][a-zA-Z0-9_-]*(\s[^<>]*)?/?)?$')     # could still become a tag
_EMOJI = re.compile('[\U0001F000-\U0001FFFF☀-➿]')


def clean_spoken(text: str) -> str:
    """Strip what the TTS must not read: code, URLs, markdown, emoji, stray tags; tidy spaces and punctuation."""
    t = re.sub(r'`[^`]*`', ' ', text)
    t = re.sub(r'https?://\S*[^\s.,!?;:]', ' ', t)
    t = re.sub(r'</?[a-zA-Z][^<>]*>', ' ', t)
    t = re.sub(r'[*_#|~\[\]{}]', ' ', t)
    t = _EMOJI.sub(' ', t)
    t = re.sub(r'\s+([,.!?;:…])', r'\1', t)
    t = re.sub(r'([,;:])(?=[,.!?;:])', '', t)
    return re.sub(r'\s+', ' ', t).strip(' ,;:')


class TagStream:
    def __init__(self):
        self.buf = ''          # unconsumed text
        self.mode = None       # None (outside), 'say', 'think', 'other' (inside an unknown tag)
        self.block = ''        # text of the current block so far (think) / pending unsent text (say)

    def feed(self, piece: str):
        """-> list of events for the newly complete parts"""
        self.buf += piece
        out = []
        while True:
            i = self.buf.find('<')
            if i < 0:
                self._text(self.buf, out); self.buf = ''
                return out
            self._text(self.buf[:i], out)
            self.buf = self.buf[i:]
            m = _TAG.match(self.buf)
            if m:
                self.buf = self.buf[m.end():]
                self._tag(m.group()[1:-1].strip().lower(), out)
            elif _TAG_PREFIX.match(self.buf) and len(self.buf) <= 32:
                return out                         # wait: may still complete into a tag
            else:                                  # a literal '<'
                self._text('<', out); self.buf = self.buf[1:]

    def close(self):
        """end of stream: an unclosed <say> is spoken only up to its last complete sentence; other blocks dropped"""
        out = []
        if self.mode == 'say':
            ends = [m.end(1) for m in _SENT_END.finditer(self.block)]
            s = clean_spoken(self.block[:ends[-1]]) if ends else ''
            if s:
                out.append(('say', s))
        self.mode, self.block, self.buf = None, '', ''
        return out

    def _tag(self, tag, out):
        name = tag.strip('/').split()[0] if tag.strip('/') else ''
        if tag.endswith('/'):                      # self-closing: only <look/>, only outside blocks
            if name == 'look' and self.mode is None:
                out.append(('look', ''))
            return
        if tag.startswith('/'):
            if self.mode == 'say' and name == 'say':
                s = clean_spoken(self.block)
                if s:
                    out.append(('say', s))
            elif self.mode == 'think' and name == 'think':
                out.append(('think', self.block.strip()))
            if self.mode is not None and (name == self.mode or self.mode == 'other'):
                self.mode, self.block = None, ''
        elif self.mode is None:
            self.mode, self.block = (name if name in TAGS else 'other'), ''
        # a tag opening inside a block is ignored (stays in the current mode)

    def _text(self, text, out):
        if not text or self.mode in (None, 'other'):
            return
        self.block += text
        if self.mode != 'say':
            return
        pos = 0
        for m in _SENT_END.finditer(self.block):
            if not m.group(2):                     # at the buffer's end: the sentence may still continue
                break
            if len(self.block[:m.end(1)].split()) >= MIN_WORDS:
                pos = m.end()
        if pos:
            s = clean_spoken(self.block[:pos])
            self.block = self.block[pos:]
            if s:
                out.append(('say', s))
