"""Talk to GLaDOS: a local LLM streaming tagged speech (protocol.py) into the student voice.

    # typed input; an OpenAI-compatible server (llama.cpp `llama-server`, vLLM, Ollama ...)
    python -m tools.chat --llm chat --url http://127.0.0.1:8080/v1 --model qwen
    # think-while-listening: llama.cpp's raw /completion with a Qwen (ChatML) model; typed words arrive as partials
    python -m tools.chat --llm raw --url http://127.0.0.1:8080
    # no server: a scripted reply, to hear the pipeline
    python -m tools.chat --llm fake --wav-out /tmp/glados_chat

Typed input stands in for Whisper: with --partials, each line is fed word by word as partial transcripts (the way a
streaming ASR delivers them), then as final. A Whisper source plugs in by calling Session.hear_partial / hear_final.
"""
import argparse
import sys

from tools.chat.llm import ChatClient, FakeClient, RawClient
from tools.chat.session import Session

FAKE = ("<say>Oh. You're back.</say>\n<think>They want the time to Kailua. Pali Highway, evening, about forty "
        "minutes.</think>\n<say>About forty minutes over the Pali.</say> <say>Longer, if you drive the way you "
        "usually do.</say>")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--llm', choices=['chat', 'raw', 'fake'], default='chat')
    ap.add_argument('--url', default='http://127.0.0.1:8080/v1')
    ap.add_argument('--model', default='local')
    ap.add_argument('--preset', default='announcer', choices=['sarcasm', 'announcer', 'deadpan', 'taunt', 'rant'])
    ap.add_argument('--decoder', help='stage-2 checkpoint (default: tts.StudentVoice)')
    ap.add_argument('--no-voice', action='store_true', help='text only')
    ap.add_argument('--no-play', action='store_true')
    ap.add_argument('--wav-out', help='also write each spoken sentence here')
    ap.add_argument('--partials', action='store_true', help='feed typed lines word by word as partial transcripts')
    args = ap.parse_args()
    llm = {'chat': lambda: ChatClient(args.url, args.model), 'raw': lambda: RawClient(args.url.removesuffix('/v1')),
           'fake': lambda: FakeClient(FAKE)}[args.llm]()
    speaker = None
    if not args.no_voice:
        from tools.chat.tts import Speaker, StudentVoice
        voice = StudentVoice(args.preset, **({'decoder': args.decoder} if args.decoder else {}))
        speaker = Speaker(voice, args.wav_out, play=not args.no_play)
    show = lambda kind, text: print(f'  [{kind}] {text}', flush=True)
    s = Session(llm, speaker, show)
    print('Type to talk (Ctrl-D to quit).', flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        if args.partials:
            words = line.split()
            for k in range(1, len(words)):
                s.hear_partial(' '.join(words[:k]))
        s.hear_final(line)
        if speaker:
            speaker.wait()


if __name__ == '__main__':
    main()
