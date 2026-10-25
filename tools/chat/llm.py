"""Streaming clients for a local LLM server.

ChatClient   OpenAI-compatible /v1/chat/completions (llama.cpp server, vLLM, Ollama, LM Studio, ...).
RawClient    llama.cpp's /completion with a hand-built ChatML prompt (Qwen's template) and prompt caching, for
             think-while-listening: the session restarts generation with an updated user turn and the assistant's
             monologue so far prefilled, and the server reuses the cached prefix.
FakeClient   a scripted stream in random-size pieces, for tests without a server.
Each yields text pieces; `cancel()` stops a running stream (barge-in).
"""
import json
import random
import threading

import requests


class _Base:
    def __init__(self):
        self._stop = threading.Event()

    def cancel(self):
        self._stop.set()

    def _sse(self, resp, pick):
        for line in resp.iter_lines(decode_unicode=True):
            if self._stop.is_set():
                resp.close(); return
            if not line or not line.startswith('data:'):
                continue
            data = line[5:].strip()
            if data == '[DONE]':
                return
            piece = pick(json.loads(data))
            if piece:
                yield piece


class ChatClient(_Base):
    def __init__(self, url='http://127.0.0.1:8080/v1', model='local', temperature=0.7, max_tokens=800):
        super().__init__()
        self.url, self.model, self.temperature, self.max_tokens = url.rstrip('/'), model, temperature, max_tokens

    def stream(self, messages, stop=None):
        self._stop.clear()
        body = {'model': self.model, 'messages': messages, 'stream': True, 'temperature': self.temperature,
                'max_tokens': self.max_tokens, **({'stop': stop} if stop else {})}
        with requests.post(f'{self.url}/chat/completions', json=body, stream=True, timeout=120) as r:
            r.raise_for_status()
            yield from self._sse(r, lambda j: (j.get('choices') or [{}])[0].get('delta', {}).get('content'))


def chatml(messages, assistant_prefix=''):
    """Qwen's ChatML template over [{'role', 'content'}] (text content), left open on the assistant turn so a
    prefilled monologue continues. Append-only history makes every turn's prompt extend the last one: the server's
    prompt cache then prefills only the new tokens."""
    body = ''.join(f"<|im_start|>{m['role']}\n{m['content']}<|im_end|>\n" for m in messages)
    return body + f'<|im_start|>assistant\n{assistant_prefix}'


class RawClient(_Base):
    def __init__(self, url='http://127.0.0.1:8080', temperature=0.7, n_predict=800):
        super().__init__()
        self.url, self.temperature, self.n_predict = url.rstrip('/'), temperature, n_predict

    def stream(self, prompt, stop=None):
        self._stop.clear()
        body = {'prompt': prompt, 'stream': True, 'cache_prompt': True, 'temperature': self.temperature,
                'n_predict': self.n_predict, 'stop': (stop or []) + ['<|im_end|>']}
        with requests.post(f'{self.url}/completion', json=body, stream=True, timeout=120) as r:
            r.raise_for_status()
            yield from self._sse(r, lambda j: j.get('content'))


class FakeClient(_Base):
    def __init__(self, script, seed=0):
        super().__init__()
        self.script, self.rng = script, random.Random(seed)

    def stream(self, *_, stop=None, **__):
        self._stop.clear()
        text, i = self.script, 0
        while i < len(text) and not self._stop.is_set():
            n = self.rng.randint(1, 6)
            piece = text[i:i + n]; i += n
            if stop and any(s in text[:i] for s in stop):
                return
            yield piece
