"""One conversation: listening (partial transcripts), thinking, speaking, barge-in.

Turn flow (RawClient, think-while-listening):
  user partials arrive  -> each one restarts generation with the updated user turn and the monologue so far
                           prefilled after '<think>'; '<say' is a stop sequence, so the model can only think
  user finished         -> generation continues from the monologue, now allowed to <say>
  each <say> sentence   -> the Speaker, in order
  user speaks again     -> barge-in: cancel the stream, flush the Speaker, start listening
With ChatClient there is no prefill, so it thinks and speaks only after the user has finished.
History keeps what was said (and only that) as the assistant's previous turns.
"""
import threading
import time

from tools.chat.llm import ChatClient, RawClient, chatml
from tools.chat.protocol import system_prompt
from tools.chat.stream import TagStream

MARGIN_S = 1.0          # keep this much speech queued when a mid-reply thought is cut off


class Session:
    def __init__(self, llm, speaker=None, on_event=None, extra_prompt=''):
        self.llm, self.speaker = llm, speaker
        self.on_event = on_event or (lambda kind, text: None)
        self.system = system_prompt(extra_prompt)
        self.history = []                      # [(user text, spoken reply)]
        self.monologue = ''                    # think text gathered while listening (RawClient)
        self.lock = threading.Lock()
        self.tok_rate = 40.0                   # tokens/s, measured online (pieces ~ tokens)

    # ---- prompt
    def _user_turn(self, text, partial):
        past = ''.join(f'User: {u}\nGLaDOS said: {a}\n' for u, a in self.history[-6:])
        tail = ' (still speaking...)' if partial else ''
        return (f'Conversation so far:\n{past}\n' if past else '') + f'User: {text}{tail}'

    # ---- listening
    def hear_partial(self, text):
        """a partial transcript while the user is still talking: think about it (RawClient only)"""
        self.barge_in()
        if not isinstance(self.llm, RawClient):
            return
        prompt = chatml(self.system, self._user_turn(text, True), '<think>' + self.monologue)
        for piece in self.llm.stream(prompt, stop=['<say', '</think>']):
            self.monologue += piece
            if self.llm._stop.is_set():
                break

    def hear_final(self, text):
        """the user finished: reply (thinking continues from the monologue, then speaks)"""
        self.barge_in()
        parser, spoken = TagStream(), []
        pre = ''
        if isinstance(self.llm, RawClient):
            pre = '<think>' + self.monologue if self.monologue else ''
            pieces = self.llm.stream(chatml(self.system, self._user_turn(text, False), pre))
            if pre:
                parser.feed(pre)
        else:
            msgs = [{'role': 'system', 'content': self.system}]
            for u, a in self.history[-6:]:
                msgs += [{'role': 'user', 'content': u}, {'role': 'assistant', 'content': f'<say>{a}</say>'}]
            msgs.append({'role': 'user', 'content': text})
            pieces = self.llm.stream(msgs)
        t0 = time.time()
        text_so_far, n_pieces, think_start = pre, 0, None
        while True:
            cut = False
            for piece in pieces:
                text_so_far += piece; n_pieces += 1
                self.tok_rate = 0.9 * self.tok_rate + 0.1 * (n_pieces / max(time.time() - t0, 1e-3))
                for kind, s in parser.feed(piece):
                    self._emit(kind, s, spoken, t0)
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
            pieces = self.llm.stream(chatml(self.system, self._user_turn(text, False), text_so_far))
            think_start = None
        for kind, s in parser.close():
            self._emit(kind, s, spoken, t0)
        self.history.append((text, ' '.join(spoken)))
        self.monologue = ''
        return spoken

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
