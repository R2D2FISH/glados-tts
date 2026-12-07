"""Word-level melody codes (prosody_codes level mode) for the real lines (real_prep.py), in the melody model's own
codebook: each word's median log-F0 vs its preset's median from that codebook, the same 50-cent bins and range. Lines
in cluster 3 (quick blurt: no preset) use the median of the preset medians.

    python -m tools.corpus.real_codes [--codebook codes_level50_distill_all.pkl] [--out codes_level50_real.pkl]
"""
import argparse
import json
import pickle
from pathlib import Path

import numpy as np

from tools.paths import DATA
from tools.student.data import load_item
from tools.student.preview import PRESETS
from tools.student.prosody_codes import level_bins, token_codes, word_levels


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--real', default=str(DATA / 'student/real_lines'))
    ap.add_argument('--codebook', default=str(DATA / 'student/codes_level50_distill_all.pkl'))
    ap.add_argument('--out', default=str(DATA / 'student/codes_level50_real.pkl'))
    args = ap.parse_args()
    cb = pickle.load(open(args.codebook, 'rb'))
    order = list(PRESETS)                      # preset index (utt suffix _pN) -> style cluster
    pm = {order[p]: v for p, v in cb['preset_median'].items()}
    fallback = float(np.median(list(pm.values())))
    real = Path(args.real)
    codes, lvs = {}, []
    for split in ('train', 'val'):
        for l in open(real / f'manifests/real_{split}.jsonl', encoding='utf-8'):
            r = json.loads(l)
            it = load_item(real / 'render/feat' / f"{r['utt']}.npz", 24000, 256)
            if it is None:
                continue
            segs, lv = word_levels(it, pm.get(r['style'], fallback))
            c, n = level_bins(lv, cb['bin'])
            codes[it.utt] = token_codes(segs, c, len(it.tokens))
            lvs.append(lv[~np.isnan(lv)])
    allv = np.concatenate(lvs)
    print(f'{len(codes)} lines, {len(allv)} voiced words: level quantiles (c) {np.quantile(allv, [.01, .1, .5, .9, .99]).round(0)}; '
          f"clipped {np.mean(np.abs(allv) > cb['range']):.4f}")
    with open(args.out, 'wb') as f:
        pickle.dump({**{k: v for k, v in cb.items() if k != 'token_codes'}, 'token_codes': codes, 'source': 'real_lines'}, f)
    print('->', args.out)


if __name__ == '__main__':
    main()
