"""Train a deep-phonemizer (forward transformer) on espeak-style IPA.

    python -m tools.corpus.train_g2p --data ~/hdd/machine-learning/tts/g2p/english.tsv \\
        --data ~/hdd/machine-learning/tts/g2p/hawaiian_public.tsv \\
        --out ~/hdd/machine-learning/tts/g2p/public --epochs 40

Data files are lang<TAB>word<TAB>ipa (tools/corpus/g2p_data.py). Languages are
en_us and haw; the frontend asks for haw only for words its classifier calls
Hawaiian. 2% of words are held out for evaluation (fixed seed). Weights and the
preprocessed data go under --out, which should be on the HDD; a model trained on
a copyrighted source stays local.
"""
import argparse
import random
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
TEMPLATE = 'forward_config_espeak_enuk.yaml'


def read(paths):
    rows = []
    for p in paths:
        for line in open(Path(p).expanduser(), encoding='utf-8'):
            lang, word, ipa = line.rstrip('\n').split('\t')
            rows.append((lang, word, ipa))
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--data', action='append', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--epochs', type=int, default=40)
    ap.add_argument('--batch', type=int, default=256)
    ap.add_argument('--d-model', type=int, default=512, help='512/6 layers ~ the stock 15M model; 192/4 ~ 2M for the Pi')
    ap.add_argument('--layers', type=int, default=6)
    ap.add_argument('--resume')
    args = ap.parse_args()

    import torch
    import dp.configs
    import dp.preprocessing.text as dpt
    from dp.preprocess import preprocess
    from dp.train import train
    # torch>=2.6 loads weights_only by default; allowlist the classes dp pickles (for --resume)
    torch.serialization.add_safe_globals([dpt.Preprocessor, dpt.LanguageTokenizer, dpt.SequenceTokenizer])

    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    rows = read(args.data)
    rng = random.Random(0)
    words = sorted({(l, w) for l, w, _ in rows})
    held = set(rng.sample(words, max(200, len(words) // 50)))
    train_rows = [(l, w, p) for l, w, p in rows if (l, w) not in held]
    val_rows = [(l, w, p) for l, w, p in rows if (l, w) in held]
    with open(out / 'heldout.tsv', 'w', encoding='utf-8') as f:
        f.writelines(f'{l}\t{w}\t{p}\n' for l, w, p in val_rows)

    cfg = yaml.safe_load(open(Path(dp.configs.__file__).parent / TEMPLATE))
    cfg['paths'] = {'checkpoint_dir': str(out / 'checkpoints'), 'data_dir': str(out / 'data')}
    pre = cfg['preprocessing']
    pre['languages'] = sorted({l for l, _, _ in rows})
    pre['text_symbols'] = ''.join(sorted({c for _, w, _ in rows for c in w}))
    pre['phoneme_symbols'] = sorted({c for _, _, p in rows for c in p})
    pre['lowercase'] = True
    cfg['model'].update(d_model=args.d_model, layers=args.layers, d_fft=args.d_model * 2)
    tr = cfg['training']
    steps_per_epoch = max(1, len(train_rows) // args.batch)
    tr.update(batch_size=args.batch, batch_size_val=args.batch, epochs=args.epochs,
              warmup_steps=min(10000, steps_per_epoch * 2), generate_steps=steps_per_epoch * 2,
              validate_steps=steps_per_epoch * 2, checkpoint_steps=steps_per_epoch * 5)
    config = out / 'config.yaml'
    yaml.safe_dump(cfg, open(config, 'w'), allow_unicode=True)

    print(f'{len(train_rows)} train / {len(val_rows)} held out; {len(pre["phoneme_symbols"])} phoneme symbols; '
          f'{steps_per_epoch} steps/epoch', flush=True)
    to_dp = lambda rs: [(l, w, p) for l, w, p in rs]
    preprocess(config_file=str(config), train_data=to_dp(train_rows), val_data=to_dp(val_rows),
               deduplicate_train_data=False)
    train(rank=0, num_gpus=1, config_file=str(config), checkpoint_file=args.resume)


if __name__ == '__main__':
    sys.path.insert(0, str(REPO))
    main()
