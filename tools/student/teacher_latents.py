"""The teacher's text-side latents, pooled per segment (prosody_codes.segments), for an upper-bound test of latent
distillation (user, 2026-10-24: "the entire structure needs contextual cues in some abstract latent format from the
teacher"). If the melody model does much better reading these instead of PhonemeNet's features, hint losses that pull
PhonemeNet towards them are worth building; if not, the gap is elsewhere (delivery, teacher randomness).

Per line, from the exact tokens the teacher rendered (render*/feat/<utt>.npz) and the prosodic style it used
(style_s):
  bert [S, 512]  PL-BERT -> bert_encoder (d_en): the sentence context the prosody predictor reads, text only
  dur  [S, 640]  the predictor's style-conditioned DurationEncoder output (512 + the 128-d style it appends):
                 text plus the line's delivery
both float16, mean over each segment's tokens.

    python -m tools.student.teacher_latents --out ~/hdd/machine-learning/tts/student/teacher_latents
"""
import argparse
import json
import time
from pathlib import Path

import numpy as np
import torch

from tools.student.prosody_codes import segments
from tools.student import packed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--sets', nargs='+', default=['render:presets_train', 'render:presets_eval', 'render_distill:distill_books_all'])
    ap.add_argument('--repo', default='../StyleTTS2')
    ap.add_argument('--config', default='Models/GLaDOS/config.yml')
    ap.add_argument('--checkpoint', default='Models/GLaDOS/epoch_2nd_00079.pth')
    ap.add_argument('--batch', type=int, default=64)
    ap.add_argument('--device', default='cuda')
    args = ap.parse_args()
    from tools.corpus.styletts2_teacher import StyleTTS2Teacher
    out = Path(args.out).expanduser(); out.mkdir(parents=True, exist_ok=True)
    w = Path(args.work)
    files = []
    for s in args.sets:
        render, man = s.split(':')
        for l in open(w / 'manifests' / f'{man}.jsonl', encoding='utf-8'):
            u = json.loads(l)['utt']
            f = w / render / 'feat' / f'{u}.npz'
            if packed.exists(f) and not (out / f'{u}.npz').exists():
                files.append(f)
    print(f'{len(files)} lines to do', flush=True)
    t = StyleTTS2Teacher(repo=args.repo, config=args.config, checkpoint=args.checkpoint, device=args.device)
    m, dev = t.model, args.device
    data = []
    for f in files:
        z = packed.load(f)
        data.append((f.stem, z['tokens'].astype(np.int64), z['style_s'].astype(np.float32)))
    data.sort(key=lambda d: len(d[1]))
    t0 = time.time()
    with torch.no_grad():
        for i in range(0, len(data), args.batch):
            bt = data[i:i + args.batch]
            L = max(len(d[1]) for d in bt)
            tok = torch.zeros(len(bt), L, dtype=torch.long)
            for j, d in enumerate(bt):
                tok[j, :len(d[1])] = torch.from_numpy(d[1])
            tok = tok.to(dev)
            lengths = torch.tensor([len(d[1]) for d in bt], device=dev)
            mask = torch.arange(L, device=dev)[None] + 1 > lengths[:, None]
            bert = m.bert(tok, attention_mask=(~mask).int())
            d_en = m.bert_encoder(bert).transpose(-1, -2)                       # [N, 512, L]
            s = torch.from_numpy(np.stack([d[2] for d in bt])).to(dev)
            dd = m.predictor.text_encoder(d_en, s, lengths, mask)               # [N, L, 640]
            d_en, dd = d_en.float().cpu().numpy(), dd.float().cpu().numpy()
            for j, (u, tk, _) in enumerate(bt):
                segs = segments(tk)
                np.savez(out / f'{u}.npz',
                         bert=np.stack([d_en[j, :, a:b].mean(1) for a, b, _ in segs]).astype(np.float16),
                         dur=np.stack([dd[j, a:b].mean(0) for a, b, _ in segs]).astype(np.float16))
            if (i // args.batch) % 200 == 0:
                print(f'{i + len(bt)} / {len(data)}, {time.time() - t0:.0f} s', flush=True)
    print(f'done -> {out}', flush=True)


if __name__ == '__main__':
    main()
