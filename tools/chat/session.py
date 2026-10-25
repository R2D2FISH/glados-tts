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
    def __init__(self, llm, speaker=None, on_event=None, extra_prompt='', camera=None, vision=None):
        self.llm, self.speaker = llm, speaker
        # <look/>: the camera (off when None) and an OpenAI-compatible chat client of a vision-capable model (the same
        # llama.cpp server started with --mmproj): the reply continues there with the frame attached
        self.camera, self.vision = camera, vision
        self.on_event = on_event or (lambda kind, text: None)
        self.system = system_prompt(extra_prompt)
        self.history = []                      # [(user text, spoken reply)]
        self.monologue = ''                    # think text gathered while listening (RawClient)
        self.lock = threading.Lock()
        self.tok_rate = 60.0                   # tokens/s, measured online (pieces ~ tokens); Flash Next: 55-80
        self.heard = ''                        # the partial transcript the current monologue last saw

    # ---- prompt
    def _user_turn(self, text, partial):
        past = ''.join(f'User: {u}\nGLaDOS said: {a}\n' for u, a in self.history[-6:])
        tail = ' (still speaking...)' if partial else ''
        return (f'Conversation so far:\n{past}\n' if past else '') + f'User: {text}{tail}'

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
            pieces = self.llm.stream(chatml(self.system, self._user_turn(text, False), text_so_far))
            think_start = None
        for kind, s in parser.close():
            self._emit(kind, s, spoken, t0)
        self.history.append((text, ' '.join(spoken)))
        self.monologue, self.heard = '', ''
        return spoken

    def _after_look(self, text, so_far):
        """capture a frame and continue the reply on the vision model with it attached"""
        so_far = so_far[:so_far.rfind('<look')] if '<look' in so_far else so_far
        jpeg = self.camera.capture() if self.camera else None
        self.on_event('look', 'frame captured' if jpeg else 'no camera: continuing blind')
        client = self.vision or (self.llm if isinstance(self.llm, ChatClient) else None)
        if client is None or jpeg is None:
            note = '(The camera is unavailable. Say so briefly and answer without it.)'
            content = [{'type': 'text', 'text': note}]
            if client is None:
                return iter(())
        else:
            content = [{'type': 'image_url', 'image_url': {'url': self.camera.data_url(jpeg)}},
                       {'type': 'text', 'text': 'This is what the camera sees right now. Continue your reply from '
                                                'exactly where you stopped, in the same <think>/<say> format.'}]
        msgs = [{'role': 'system', 'content': self.system},
                {'role': 'user', 'content': self._user_turn(text, False)},
                {'role': 'assistant', 'content': so_far + '<look/>'},
                {'role': 'user', 'content': content}]
        return client.stream(msgs)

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
