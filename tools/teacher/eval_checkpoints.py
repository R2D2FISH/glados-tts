"""Render listening-test clips for StyleTTS2 checkpoints (and baselines).

    python -m tools.teacher.eval_checkpoints 9 19 39            # fine-tuned epochs (0-based ids)
    python -m tools.teacher.eval_checkpoints zeroshot           # LibriTTS checkpoint, no fine-tuning
    python -m tools.teacher.eval_checkpoints current            # the existing ForwardTacotron (ONNX)

Each system is rendered for every set in SETS into <folder>/<system>/<id>.wav, which is
the layout tools/corpus/listen.py reads. Lines that already have a wav are skipped, so it
is safe to rerun. Runs on the CPU by default so it can share the machine with training
(about real time with 4 threads).
"""
import argparse
import csv
import gc
import os
import sys

import numpy as np
import soundfile as sf

sys.path.insert(0, os.getcwd())

SETS = {'corpus/holdout.tsv': 'corpus/finetune_eval', 'corpus/novel_eval.tsv': 'corpus/novel_eval'}


def system_name(spec):
    if spec == 'current':
        return 'current_forwardtacotron'
    return spec if not spec.isdigit() else f'ft_epoch{int(spec) + 1:02d}'


def load(spec, device):
    if spec == 'current':
        from tools.corpus.teachers import GladosTeacher
        return GladosTeacher()
    from tools.corpus.styletts2_teacher import StyleTTS2Teacher
    if spec == 'zeroshot':
        config, ckpt = 'Models/LibriTTS/config.yml', 'Models/LibriTTS/epochs_2nd_00020.pth'
    else:
        config, ckpt = 'Models/GLaDOS/config.yml', f'Models/GLaDOS/epoch_2nd_{int(spec):05d}.pth'
    # same settings as the zero-shot baseline, so systems are compared like for like
    return StyleTTS2Teacher(repo='../StyleTTS2', config=config, checkpoint=ckpt, ref='corpus/refs_p2',
                            alpha=0.3, beta=0.7, seed=0, device=device)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('systems', nargs='+', help='epoch ids, "zeroshot" or "current"')
    ap.add_argument('--device', default='cpu')
    ap.add_argument('--threads', type=int, default=4)
    args = ap.parse_args()

    import torch
    torch.set_num_threads(args.threads)
    for spec in args.systems:
        todo = []
        for tsv, folder in SETS.items():
            out = os.path.join(folder, system_name(spec))
            rows = list(csv.DictReader(open(tsv, encoding='utf-8'), delimiter='\t', quoting=csv.QUOTE_NONE))
            todo += [(r, out) for r in rows if not os.path.exists(os.path.join(out, r['id'] + '.wav'))]
        if not todo:
            continue
        t = load(spec, args.device)
        for r, out in todo:
            os.makedirs(out, exist_ok=True)
            a = np.clip(np.asarray(t.synthesize(r['text'], ''), np.float32), -1, 1)
            path = os.path.join(out, r['id'] + '.wav')
            sf.write(path + '.tmp', a, t.sample_rate, format='WAV')
            os.replace(path + '.tmp', path)
        print(f'{system_name(spec)}: {len(todo)} clips', flush=True)
        del t
        gc.collect()


if __name__ == '__main__':
    main()
