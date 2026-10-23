"""Render a manifest with the teacher: audio plus everything a student needs.

StyleTTS2 (default, `render_styletts2`; manifests built with the espeak alphabet).
Per utterance this writes
  wav/<utt>.wav          24 kHz int16
  feat/<utt>.npz         tokens, dur (frames of 600 samples = 25 ms per token),
                         f0 and energy (one value per 300 samples)
and appends utt|phonemes|duration frames to metadata.<shard>.csv. Mels are left to each
student, since students differ in sample rate and mel setup.

ForwardTacotron (`render`, the old teacher; manifests built with --alphabet dp).
Per utterance this writes
  wav/<utt>.wav          22.05 kHz int16 from the teacher vocoder
  feat/<utt>.npz         tokens, mel_post (80 x T), dur, pitch, energy
and appends to metadata.csv (utt|phonemes|frames). The per-token durations
mean the student acoustic model trains without an aligner, and (mel, wav)
pairs from the teacher vocoder are ready-made vocoder-student data.

Shard with --shard i/n to spread across processes or machines; finished
utterances are skipped, so it resumes after an interruption.
"""
import json
import sys
import time
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def render_styletts2(manifest: Path, out: Path, checkpoint: str, config: str, ref: str,
                     repo: str = '../StyleTTS2', shard: str = '0/1', device: str = 'auto', limit: int = 0,
                     alpha: float = 0.3, beta: float = 0.7, seed: int = 0, shape=None,
                     lexicons=(), fixed_noise=None, styles=None, prosody_only=False) -> int:
    """shape: tools.corpus.prosody.Shape for the duration shaping around Hawaiian
    names (None: its defaults); lexicons: Hawaiian word lists for finding them;
    styles: [k, 256] style vectors (cluster centres) for rows that name one with
    an integer 'style' field; other rows use the reference style. prosody_only: features only (no decoder, no wav),
    for distilling the teacher's prosody onto more text."""
    import torch
    from tools.corpus.frontend import Frontend
    from tools.corpus.prosody import Shape, hawaiian_spans, token_scale
    from scipy.io.wavfile import write as write_wav
    from tools.corpus.styletts2_teacher import StyleTTS2Teacher

    if device == 'auto':
        device = 'cuda' if torch.cuda.is_available() else 'cpu'
    k, n = map(int, shard.split('/'))
    teacher = None
    fe = Frontend(lexicons=lexicons)
    shape = shape or Shape()
    if not prosody_only:
        (out / 'wav').mkdir(parents=True, exist_ok=True)
    (out / 'feat').mkdir(parents=True, exist_ok=True)
    meta = open(out / f'metadata.{k}.csv', 'a', encoding='utf-8')
    done = 0
    t0 = time.time()
    with open(manifest, encoding='utf-8') as f:
        for i, line in enumerate(f):
            if i % n != k:
                continue
            row = json.loads(line)
            utt = row['utt']
            if (out / 'feat' / f'{utt}.npz').exists():
                continue
            if len(row['phonemes']) > 500:          # PL-BERT's 512 positions (one token per phoneme character)
                print(f'skip {utt}: {len(row["phonemes"])} phoneme characters')
                continue
            if 'ˈ' not in row['phonemes'] and 'ˌ' not in row['phonemes']:
                raise SystemExit(f'{manifest}: phonemes are not espeak-style; rebuild with --alphabet espeak')
            if teacher is None:
                teacher = StyleTTS2Teacher(repo=repo, config=config, checkpoint=checkpoint, ref=ref,
                                           alpha=alpha, beta=beta, seed=seed + k, device=device)
            # StyleTTS2 has no speaking-rate knob; alpha scales the predicted durations
            teacher.length_scale = 1.0 / float(row.get('alpha') or 1.0)
            scale = None
            if 'hawaiian' in (row.get('tags') or []):
                scale = token_scale(row['phonemes'], hawaiian_spans(fe, row['text'], row['phonemes']), shape)
            if row.get('noise_seed') is not None:
                teacher.rng.manual_seed(int(row['noise_seed']))     # a preset's own fixed noise
            elif fixed_noise is not None:
                # the same diffusion noise for every utterance: prosody stays text-driven
                # (beta) but becomes a consistent, learnable function of the text
                teacher.rng.manual_seed(int(fixed_noise))
            ref_s = None
            if styles is not None and row.get('style') is not None:
                ref_s = torch.as_tensor(styles[int(row['style'])], dtype=torch.float32, device=device)[None]
            audio, feat = teacher.synthesize(row['text'], row['phonemes'], features=True, token_scale=scale, ref_s=ref_s,
                                             prosody_only=prosody_only)
            if row.get('style') is not None:
                feat['style_cluster'] = np.int16(row['style'])
            if row.get('preset') is not None:
                feat['preset'] = np.int16(row['preset'])
            if audio is not None:
                write_wav(out / 'wav' / f'{utt}.wav', teacher.sample_rate,
                          (np.clip(audio, -1, 1) * 32767).astype(np.int16))
            np.savez_compressed(out / 'feat' / f'{utt}.npz', **feat)
            meta.write(f"{utt}|{row['phonemes']}|{int(feat['dur'].sum())}\n")
            done += 1
            if done % 100 == 0:
                meta.flush()
                print(f'{done} rendered, {done / (time.time() - t0):.2f} utt/s')
            if limit and done >= limit:
                break
    meta.close()
    return done


def render(manifest: Path, out: Path, model: Path, vocoder: Path, emb: Path,
           shard: str = '0/1', device: str = 'auto', limit: int = 0) -> int:
    import torch
    from scipy.io.wavfile import write as write_wav
    from utils.text.tokenizer import Tokenizer

    if device == 'auto':
        device = 'cuda' if torch.cuda.is_available() else 'cpu'
    k, n = map(int, shard.split('/'))
    tts = torch.jit.load(str(model), map_location=device)
    voc = torch.jit.load(str(vocoder), map_location=device)
    speaker = torch.load(str(emb), map_location=device)
    tok = Tokenizer()
    (out / 'wav').mkdir(parents=True, exist_ok=True)
    (out / 'feat').mkdir(parents=True, exist_ok=True)
    meta = open(out / f'metadata.{k}.csv', 'a', encoding='utf-8')
    done = 0
    t0 = time.time()
    with open(manifest, encoding='utf-8') as f:
        for i, line in enumerate(f):
            if i % n != k:
                continue
            row = json.loads(line)
            utt = row['utt']
            if (out / 'feat' / f'{utt}.npz').exists():
                continue
            ids = tok(row['phonemes'])
            if not ids:
                continue
            x = torch.as_tensor(ids, dtype=torch.long, device=device).unsqueeze(0)
            with torch.no_grad():
                o = tts.generate_jit(x, speaker, float(row['alpha']))
                mel = o['mel_post']
                audio = voc(mel.to(device)).squeeze().clamp(-1, 1).cpu().numpy()
            write_wav(out / 'wav' / f'{utt}.wav', 22050, (audio * 32767).astype(np.int16))
            np.savez_compressed(out / 'feat' / f'{utt}.npz', tokens=np.array(ids, dtype=np.int16),
                                **{key: o[key].squeeze(0).cpu().numpy().astype(np.float32)
                                   for key in ('mel_post', 'dur', 'pitch', 'energy') if key in o})
            meta.write(f"{utt}|{row['phonemes']}|{mel.shape[-1]}\n")
            done += 1
            if done % 100 == 0:
                meta.flush()
                print(f'{done} rendered, {done / (time.time() - t0):.2f} utt/s')
            if limit and done >= limit:
                break
    meta.close()
    return done
