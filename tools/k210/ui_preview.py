"""A preview of the board's Gutenberg demo screen: glados-k210/uisim (the board's ui crate on the host) driven by real
speech. Sentences of a Gutenberg book go through the device G2P (its host build: normalizer, frontend, long-sentence
splitter) and the host student (the device's tokens, its own audio and durations); uisim types them in step and
ffmpeg muxes frames + audio into an MP4 (scaled x3, nearest neighbour).

    python -m tools.k210.ui_preview BOOK.txt OUT.mp4 [--paragraphs 3] [--skip 0] [--preset announcer]
"""
import argparse
import re
import subprocess
import tempfile
from pathlib import Path

import numpy as np

from tools.corpus.g2p_context import WORD
from tools.k210.g2p_check import K210, Core

SR = 24000
# stand-ins for the board's own start-up log (it prints its real steps and timings)
BOOT = ['K210 rv64gc x2 @ 390 MHz', 'sd: /TTS mounted', 'g2p: espeak-ng 1.52.0 en-us core, normalizer, frontend',
        'kpu: decoder chain loaded', 'f0net: presets 0 1 2 4 5', 'phonemenet: int8 weights', 'tunegru: loaded',
        'head: int8, both harts', 'hart1: up', 'glados: ready']


def paragraphs(path):
    """tools.corpus.g2p_context.gutenberg_sentences, kept per paragraph"""
    t = Path(path).read_text(encoding='utf-8', errors='replace').replace('\r', '')
    a, b = t.find('*** START OF'), t.find('*** END OF')
    t = t[t.find('\n', a) + 1:b] if a >= 0 and b > a else t
    t = re.sub(r'_([^_]+)_', r'\1', t)
    for p in (re.sub(r'\s+', ' ', p).strip() for p in re.split(r'\n\s*\n', t)):
        if len(p) < 20 or p.isupper():
            continue
        s = [s.strip() for s in re.split(r'(?<=[.!?])\s+(?=["“A-Z])', p) if len(WORD.findall(s)) >= 3]
        if s:
            yield s


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('book')
    ap.add_argument('out')
    ap.add_argument('--paragraphs', type=int, default=3)
    ap.add_argument('--skip', type=int, default=0, help='paragraphs to skip first')
    ap.add_argument('--preset', default='announcer')
    ap.add_argument('--title', default=None)
    a = ap.parse_args()
    import torch
    from tools.chat.tts import StudentVoice
    core = Core()
    voice = StudentVoice(preset=a.preset)
    paras = list(paragraphs(a.book))[a.skip:a.skip + a.paragraphs]
    title = a.title or Path(a.book).stem
    tmp = Path(tempfile.mkdtemp(prefix='uisim', dir='/dev/shm'))
    script = [f'B\t[{0.1 * k + 0.02 * k * k:12.6f}] {b}' for k, b in enumerate(BOOT)] + [f'T\tbook: {title}']
    n = 0
    for p in paras:
        first = True
        for s in p:
            for piece, tok in core.lines(s):
                with torch.no_grad():
                    y, dur = voice.fs.full_student(voice.phon, voice.f0net, voice.sproj, voice.dec, voice.head,
                                                   np.asarray(tok, np.int64), voice.style, SR, 256, voice.dev,
                                                   cents=voice.cents, melody=voice.melody)
                pcm = tmp / f'{n:04d}.raw'
                pcm.write_bytes((np.clip(y, -1, 1) * 32767).astype('<i2').tobytes())
                script.append(('P\n' if first and n else '') + '\t'.join(
                    ['L', a.preset, str(pcm), core.display(piece), ','.join(map(str, tok)), ','.join(map(str, dur.tolist()))]))
                first = False
                n += 1
                print(f'{n}: {len(tok)} tokens, {len(y) / SR:.1f} s  {piece[:70]}', flush=True)
    (tmp / 'script.txt').write_text('\n'.join(script) + '\n')
    sim = K210 / 'uisim/target/x86_64-unknown-linux-gnu/release/uisim'
    subprocess.run(['cargo', 'build', '--release'], cwd=K210 / 'uisim', check=True, capture_output=True)
    with open(tmp / 'video.raw', 'wb') as f:
        subprocess.run([str(sim), str(tmp / 'script.txt'), str(tmp / 'audio.raw')], stdout=f, check=True)
    subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb565le', '-s', '320x240', '-r', '30',
                    '-i', str(tmp / 'video.raw'), '-f', 's16le', '-ar', str(SR), '-ac', '1', '-i', str(tmp / 'audio.raw'),
                    '-vf', 'scale=960:720:flags=neighbor', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-crf', '18',
                    '-c:a', 'aac', '-b:a', '128k', '-shortest', a.out], check=True)
    for f in tmp.iterdir():
        f.unlink()
    tmp.rmdir()
    print(f'{a.out}: {n} lines')


if __name__ == '__main__':
    main()
