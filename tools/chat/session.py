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
import re
import threading
import time

from tools.chat.llm import ChatClient, RawClient, chatml
from tools.chat.protocol import system_prompt
from tools.chat.stream import TagStream


class Session:
    def __init__(self, llm, speaker=None, on_event=None, extra_prompt=''):
        self.llm, self.speaker = llm, speaker
        self.on_event = on_event or (lambda kind, text: None)
        self.system = system_prompt(extra_prompt)
        self.history = []                      # [(user text, spoken reply)]
        self.monologue = ''                    # think text gathered while listening (RawClient)
        self.lock = threading.Lock()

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
        for piece in pieces:
            for kind, s in parser.feed(piece):
                self._emit(kind, s, spoken, t0)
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
