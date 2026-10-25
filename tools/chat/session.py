"""One conversation: listening (partial transcripts), thinking, speaking, looking, barge-in, memory.

Turn flow (RawClient, think-while-listening):
  user partials arrive  -> each restarts generation with the updated live user turn and the monologue so far
                           prefilled after '<think>'; '<say' is a stop sequence, so the model can only think
  user finished         -> generation continues from the monologue, now allowed to <say>
  each <say> line       -> the Speaker, in order; a mid-reply <think> may run only as long as the queued speech
  <look/>               -> one camera frame; the reply continues on the vision model with it attached
  user speaks again     -> barge-in: cancel the stream, flush the Speaker, start listening
With ChatClient there is no prefill, so it thinks and speaks only after the user has finished.

Memory is append-only and verbatim (the user, 2026-10-24: 262k context, 6-needle haystack passed at 200k+ with
decoys): past turns are real user / assistant messages that never change, so each prompt extends the previous one and
the server's prompt cache prefills only the new tokens; rewriting history would force a re-prefill of everything
after the change. Stored per assistant turn: what was said, plus "Seen: ..." (her first thought after a look; frames
themselves are not kept), plus her thoughts with keep_thoughts. Compaction is a rare fallback (compact_at tokens,
~4 characters a token): the oldest half becomes a summary in the system prompt, run only by idle(), since the
re-prefill after it costs ~0.5 s per 1000 tokens of history.
"""
import time

from tools.chat.llm import ChatClient, RawClient, chatml
from tools.chat.protocol import system_prompt
from tools.chat.stream import TagStream

MARGIN_S = 1.0          # keep this much speech queued when a mid-reply thought is cut off


class Session:
    def __init__(self, llm, speaker=None, on_event=None, extra_prompt='', camera=None, vision=None,
                 keep_thoughts=False, compact_at=150_000):
        self.llm, self.speaker = llm, speaker
        # <look/>: the camera (off when None) and an OpenAI-compatible chat client of a vision-capable model (the same
        # llama.cpp server started with --mmproj): the reply continues there with the frame attached
        self.camera, self.vision = camera, vision
        self.on_event = on_event or (lambda kind, text: None)
        self.system = system_prompt(extra_prompt)
        self.summary = ''                      # compacted early conversation (rarely used)
        self.history = []                      # [{'user': str, 'assistant': str}], append-only
        self.keep_thoughts, self.compact_at = keep_thoughts, compact_at
        self.monologue = ''                    # think text gathered while listening (RawClient)
        self.tok_rate = 60.0                   # tokens/s, measured online (pieces ~ tokens); Flash Next: 55-80
        self.heard = ''                        # the partial transcript the current monologue last saw

    # ---- prompt (append-only: system, then every past turn verbatim, then the live user turn)
    def _messages(self, text, partial=False):
        sys = self.system + (f'\n\nEarlier in this conversation (summary):\n{self.summary}' if self.summary else '')
        msgs = [{'role': 'system', 'content': sys}]
        for h in self.history:
            msgs += [{'role': 'user', 'content': h['user']}, {'role': 'assistant', 'content': h['assistant']}]
        msgs.append({'role': 'user', 'content': text + (' (still speaking...)' if partial else '')})
        return msgs

    def context_tokens(self):
        return sum(len(m['content']) for m in self._messages('')) // 4

    # ---- listening
    def hear_partial(self, text):
        """a partial transcript while the user is still talking: think about it (RawClient only)"""
        if not isinstance(self.llm, RawClient):
            self.barge_in()
            return
        # restart only when at least 2 new words arrived: at ~60 tok/s a restart per ASR update leaves little thinking
        if len(text.split()) - len(self.heard.split()) < 2 and self.heard and text.startswith(self.heard[:len(text)]):
            return
        self.barge_in()
        self.heard = text
        for piece in self.llm.stream(chatml(self._messages(text, True), '<think>' + self.monologue), stop=['<say', '</think>']):
            self.monologue += piece
            if self.llm._stop.is_set():
                break

    def hear_final(self, text):
        """the user finished: reply (thinking continues from the monologue, then speaks)"""
        self.barge_in()
        parser, spoken, seen = TagStream(), [], []
        pre = '<think>' + self.monologue if (self.monologue and isinstance(self.llm, RawClient)) else ''
        if isinstance(self.llm, RawClient):
            pieces = self.llm.stream(chatml(self._messages(text), pre))
            if pre:
                parser.feed(pre)
        else:
            pieces = self.llm.stream(self._messages(text))
        t0 = time.time()
        text_so_far, n_pieces, think_start = pre, 0, None
        while True:
            cut = False
            for piece in pieces:
                text_so_far += piece; n_pieces += 1
                self.tok_rate = 0.9 * self.tok_rate + 0.1 * (n_pieces / max(time.time() - t0, 1e-3))
                look = False
                for kind, s in parser.feed(piece):
                    if kind == 'look':
                        look = True
                    else:
                        self._emit(kind, s, spoken, t0)
                if look:
                    self.llm.cancel()
                    pieces = self._after_look(text, text_so_far)
                    text_so_far += '<look/>'
                    for p2 in pieces:      # the continuation, seen through the camera (no budget cuts here)
                        text_so_far += p2
                        for kind, s in parser.feed(p2):
                            if kind == 'think' and not seen:        # her first read of the frame: the visual memory
                                seen.append(s)
                            if kind != 'look':                     # one look per reply
                                self._emit(kind, s, spoken, t0)
                    break
                # think budget (RawClient): a thought after speech has started may only last as long as the speech
                # already queued, minus a margin; past that it is closed for the model and the reply goes on
                if parser.mode == 'think' and spoken:
                    think_start = think_start if think_start is not None else len(text_so_far)
                    budget = (self.speaker.backlog() - MARGIN_S) * self.tok_rate if self.speaker else float('inf')
                    used = (len(text_so_far) - think_start) / 4            # ~4 characters a token
                    if isinstance(self.llm, RawClient) and used > max(budget, 0):
                        self.llm.cancel(); cut = True
                        self.on_event('budget', f'thought cut at ~{used:.0f} tokens (backlog {self.speaker.backlog():.1f} s)')
                        break
                else:
                    think_start = None
            if not cut:
                break
            text_so_far += '</think>\n<say>'
            for kind, s in parser.feed('</think>\n<say>'):
                self._emit(kind, s, spoken, t0)
            pieces = self.llm.stream(chatml(self._messages(text), text_so_far))
            think_start = None
        for kind, s in parser.close():
            self._emit(kind, s, spoken, t0)
        if self.keep_thoughts:
            stored = text_so_far.strip()
        else:
            stored = ''.join(f'<say>{s}</say>' for s in spoken)
            if seen:
                stored = f'<think>Seen: {seen[0]}</think>' + stored
        self.history.append({'user': text, 'assistant': stored})
        self.monologue, self.heard = '', ''
        return spoken

    def _after_look(self, text, so_far):
        """capture a frame and continue the reply on the vision model with it attached"""
        so_far = so_far[:so_far.rfind('<look')] if '<look' in so_far else so_far
        jpeg = self.camera.capture() if self.camera else None
        self.on_event('look', 'frame captured' if jpeg else 'no camera: continuing blind')
        client = self.vision or (self.llm if isinstance(self.llm, ChatClient) else None)
        if client is None:
            return iter(())
        if jpeg is None:
            content = [{'type': 'text', 'text': '(The camera is unavailable. Say so briefly and answer without it.)'}]
        else:
            content = [{'type': 'image_url', 'image_url': {'url': self.camera.data_url(jpeg)}},
                       {'type': 'text', 'text': 'This is what the camera sees right now. Continue your reply from '
                                                'exactly where you stopped, in the same <think>/<say> format.'}]
        msgs = self._messages(text) + [{'role': 'assistant', 'content': so_far + '<look/>'},
                                       {'role': 'user', 'content': content}]
        return client.stream(msgs)

    # ---- memory
    def idle(self):
        """call in a long quiet stretch: compact only past compact_at tokens (the oldest half of the turns becomes a
        summary in the system prompt; the following re-prefill is the cost, so never between lines)"""
        if self.context_tokens() < self.compact_at or len(self.history) < 4:
            return False
        half = len(self.history) // 2
        old = ''.join(f"User: {h['user']}\nGLaDOS: {h['assistant']}\n" for h in self.history[:half])
        msgs = [{'role': 'system', 'content': 'Summarize this conversation between GLaDOS and the user for her own '
                 'memory: facts about the user, plans, things she saw, running jokes and insults worth reusing. '
                 'Terse notes, one per line, no more than 40 lines.'},
                {'role': 'user', 'content': (f'Earlier summary:\n{self.summary}\n\n' if self.summary else '') + old}]
        client = self.llm if isinstance(self.llm, ChatClient) else (self.vision or None)
        if client is None:                     # raw-only setup: summarize through the raw endpoint
            notes = ''.join(self.llm.stream(chatml(msgs)))
        else:
            notes = ''.join(client.stream(msgs))
        self.summary, self.history = notes.strip(), self.history[half:]
        self.on_event('memory', f'compacted {half} turns into {len(self.summary) // 4} tokens of notes')
        return True

    def _emit(self, kind, s, spoken, t0):
        if kind == 'say':
            spoken.append(s)
            if self.speaker:
                self.speaker.say(s)
        self.on_event(kind, s if kind == 'say' else f'{s}  [{time.time() - t0:.2f} s]')

    def barge_in(self):
        self.llm.cancel()
        if self.speaker:
            self.speaker.flush()
