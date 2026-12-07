"""The real GLaDOS lines as student training data (2026-10-31): the teacher fine-tune's own lines (corpus/styletts2_ft:
train_list + val_list, 24 kHz wavs, the phonemes it trained on) in the student's per-utterance format, so the
existing loaders (data.load_item) read them unchanged.

Per line, each target the way the teacher's training made it (StyleTTS2 train_finetune.py):
- tokens: [0] + TextCleaner(phonemes) (the teacher's inference tokens; the training pad at the end is dropped)
- dur (frames of 600 samples): the teacher's text aligner on the real mel, monotonic path (maximum_path), the first
  len(tokens) column sums (checked on teacher renders with known durations: mean |error| 0.28 frames, sums exact)
- f0 (Hz, hop 300): the teacher's pitch extractor (JDC) on the real mel; energy: its log_norm of the mel
- style_ref / style_s: the line's style vector (style_clusters/real_styles.npz), style_cluster: its preset cluster
Held out: the fine-tune's 40 val lines plus every 46th train line (~60), never trained on.

    python -m tools.corpus.real_prep [--out DATA/student/real_lines]
-> OUT/render/feat/<id>.npz, OUT/render/wav/<id>.wav, OUT/manifests/real_{train,val}.jsonl
"""
import argparse
import json
import shutil
import sys
from pathlib import Path

import numpy as np
import torch

from tools.paths import DATA
from tools.corpus.styletts2_teacher import StyleTTS2Teacher

HERE = Path(__file__).resolve().parents[2]
REPO = HERE.parent / 'StyleTTS2'
FT = HERE / 'corpus/styletts2_ft'


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', default=str(DATA / 'student/real_lines'))
    args = ap.parse_args()
    out = Path(args.out)
    for d in ('render/feat', 'render/wav', 'manifests'):
        (out / d).mkdir(parents=True, exist_ok=True)
    T = StyleTTS2Teacher(repo=str(REPO), config='Models/GLaDOS/config.yml', checkpoint='Models/GLaDOS/epoch_2nd_00079.pth')
    sys.path.insert(0, str(REPO))
    from monotonic_align import mask_from_lens, maximum_path
    m, dev = T.model, T.device
    n_down = m.text_aligner.n_down
    sty = np.load(DATA / 'style_clusters/real_styles.npz', allow_pickle=True)
    vec = {str(i): v for i, v in zip(sty['ids'], sty['vecs'])}
    cl = {}
    for line in open(DATA / 'style_clusters/clusters.tsv', encoding='utf-8').read().splitlines()[1:]:
        f = line.split('\t')
        cl[f[1]] = int(f[0])
    text = {}
    meta = HERE.parent / 'ForwardTacotron/datasets/GLaDOS/metadata.csv'
    for line in open(meta, encoding='utf-8'):
        f = line.rstrip('\n').split('|')
        if len(f) >= 3:
            text[f[0]] = f[2]
    lists = {'train': [l.rstrip('\n').split('|') for l in open(FT / 'train_list.txt', encoding='utf-8') if l.strip()],
             'val': [l.rstrip('\n').split('|') for l in open(FT / 'val_list.txt', encoding='utf-8') if l.strip()]}
    held = {r[0] for r in lists['train'][::46]}
    rows = {'train': [], 'val': []}
    skipped = 0
    for split, lst in lists.items():
        for wav_name, phonemes, _ in lst:
            uid = Path(wav_name).stem
            if uid not in vec or uid not in cl:
                skipped += 1
                continue
            import scipy.io.wavfile as wavfile
            sr, w = wavfile.read(FT / 'wavs' / wav_name)
            assert sr == 24000, (wav_name, sr)
            wf = w.astype(np.float32) / (32768.0 if w.dtype == np.int16 else 1.0)
            mel = T._mel(wf)
            F_ = mel.shape[-1] - (mel.shape[-1] % 2)
            mel = mel[..., :F_]
            tok = [0] + T.cleaner(phonemes)
            texts = torch.LongTensor(tok + [0])[None].to(dev)
            ml = torch.LongTensor([F_]).to(dev)
            with torch.no_grad():
                mask = torch.arange(F_ // 2 ** n_down, device=dev)[None] + 1 > (ml // 2 ** n_down)[:, None]
                _, _, attn = m.text_aligner(mel, mask, texts)
                attn = attn.transpose(-1, -2)[..., 1:].transpose(-1, -2)
                mono = maximum_path(attn, mask_from_lens(attn, torch.LongTensor([texts.shape[1]]).to(dev), ml // 2 ** n_down))
                d = mono.sum(-1)[0].cpu().numpy().astype(np.int64)
                f0, _, _ = m.pitch_extractor(mel.unsqueeze(1))          # Hz per mel frame (batch dim squeezed for one line)
                en = torch.log(torch.exp(mel * 4 - 4).norm(dim=1))           # StyleTTS2 utils.log_norm
            dur = d[:len(tok)].copy()
            dur[-1] += d[len(tok):].sum()                                     # the pad's frames (normally 0)
            v = vec[uid]
            np.savez(out / 'render/feat' / f'{uid}.npz', tokens=np.asarray(tok, np.int16), dur=dur.astype(np.int16),
                     f0=f0.reshape(-1).cpu().numpy().astype(np.float32), energy=en[0].cpu().numpy().astype(np.float32),
                     style_ref=v[:128].astype(np.float32), style_s=v[128:].astype(np.float32), style_cluster=np.int16(cl[uid]))
            shutil.copyfile(FT / 'wavs' / wav_name, out / 'render/wav' / f'{uid}.wav')
            sp = 'val' if split == 'val' or wav_name in held else 'train'
            rows[sp].append({'utt': uid, 'text': text.get(uid, ''), 'spoken': text.get(uid, ''), 'phonemes': phonemes,
                             'style': cl[uid], 'preset': cl[uid], 'est_sec': round(len(w) / sr, 2)})
            n = len(rows['train']) + len(rows['val'])
            if n % 100 == 0:
                print(f'{n} lines', flush=True)
    for sp, rs in rows.items():
        with open(out / f'manifests/real_{sp}.jsonl', 'w', encoding='utf-8') as fh:
            for r in rs:
                fh.write(json.dumps(r) + '\n')
    print(f"train {len(rows['train'])}, held out {len(rows['val'])}, skipped {skipped} (no style vector)", flush=True)


if __name__ == '__main__':
    main()
