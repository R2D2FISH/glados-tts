"""Manifest of corpus lines re-rendered with a delivery-style cluster's style.

    python -m tools.corpus.style_manifest --clusters ~/hdd/machine-learning/tts/style_clusters/clustering.npz \\
        --out corpus_work/manifests/styles.jsonl

Each row copies a base/ft_nav line (normal speaking rate) and adds 'style': the
index of a style cluster (tools.corpus.teacher.render_styletts2 renders it with
that cluster's centre as the reference style). Nav asides follow their situation
(the event-driven presets in docs/SPEC.md); everything else draws a cluster
uniformly, so the student sees the whole style space.
"""
import argparse
import json
import random
from pathlib import Path

import numpy as np

# cluster ids from the 2026-10-15 clustering (docs/SPEC.md, "Style presets")
ANNOUNCER, SARCASTIC, DEADPAN, BLURT, TAUNT, RANT = 2, 0, 1, 3, 4, 5
NAV_ASIDE_STYLE = {'start': [ANNOUNCER], 'turn': [DEADPAN, TAUNT], 'continue': [DEADPAN],
                   'highway': [DEADPAN, ANNOUNCER], 'uturn': [TAUNT, RANT], 'arrive': [SARCASTIC], 'any': [DEADPAN, TAUNT]}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--clusters', required=True)
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--out', required=True)
    ap.add_argument('--n-general', type=int, default=6000)
    ap.add_argument('--n-nav', type=int, default=3000)
    ap.add_argument('--seed', type=int, default=0)
    args = ap.parse_args()
    k = int(np.load(Path(args.clusters).expanduser())['k'])
    rng = random.Random(args.seed)
    keep = set((Path(args.work) / 'render' / 'keep.txt').read_text().split())
    rows = []
    for name in ('base', 'ft_nav'):
        for line in open(Path(args.work) / 'manifests' / f'{name}.jsonl', encoding='utf-8'):
            r = json.loads(line)
            if r['alpha'] == 1.0 and r['utt'] in keep:
                rows.append(r)
    nav = [r for r in rows if r['category'] in ('nav_glados', 'nav_terse', 'nav_verbal', 'hawaiian')]
    gen = [r for r in rows if r not in nav]
    out = []
    for r in rng.sample(gen, min(args.n_general, len(gen))):
        out.append({**r, 'style': rng.randrange(k)})
    for r in rng.sample(nav, min(args.n_nav, len(nav))):
        ctx = next((t for t in (r.get('tags') or []) if t in NAV_ASIDE_STYLE), None)
        style = rng.choice(NAV_ASIDE_STYLE[ctx]) if r['category'] == 'nav_glados' and ctx else rng.choice([ANNOUNCER, DEADPAN])
        out.append({**r, 'style': style})
    with open(args.out, 'w', encoding='utf-8') as f:
        for r in out:
            r = {**r, 'utt': f"{r['id']}_s{r['style']}"}
            f.write(json.dumps(r, ensure_ascii=False) + '\n')
    print(f'{len(out)} rows -> {args.out}')


if __name__ == '__main__':
    main()
