"""Corpus manifest rendered under tone presets (cluster style + that cluster's fixed noise).

    python -m tools.corpus.preset_manifest --out corpus_work/manifests/presets.jsonl

Each preset is (a style cluster's centre as the reference style, one fixed diffusion
seed chosen for that cluster: style_clusters/preset_seeds.json), so the teacher is a
deterministic function of text + preset and the student can learn both. Every base
and eval item (all speaking rates) gets one preset, chosen by context where there
is one (nav events, generator mode) and at random otherwise; a paired subset is
rendered under two more presets so the student learns what a preset changes
independently of the text. Rows carry 'preset' (index into PRESETS), 'style'
(cluster) and 'noise_seed'.
"""
import argparse
import json
import random
from pathlib import Path
from tools.paths import DATA

PRESETS = ['sarcasm', 'announcer', 'deadpan', 'taunt', 'rant']
CLUSTER = {'sarcasm': 0, 'announcer': 2, 'deadpan': 1, 'taunt': 4, 'rant': 5}
BY_CATEGORY = {   # weights over PRESETS (sarcasm, announcer, deadpan, taunt, rant)
    'prose': (4, 1, 3, 3, 1), 'home': (2, 3, 4, 1, 0), 'agent': (3, 2, 3, 2, 1), 'internet': (1, 3, 5, 1, 0),
    'books': (1, 3, 5, 1, 1), 'nav_terse': (0, 5, 4, 1, 0), 'nav_verbal': (0, 5, 4, 1, 0), 'hawaiian': (0, 5, 4, 1, 0),
    'place_names': (0, 4, 5, 1, 0), 'numbers': (0, 4, 5, 1, 0), 'hard_text': (2, 2, 3, 2, 1), 'simple': (2, 2, 3, 2, 1),
    'vocoder_stress': (2, 2, 3, 2, 1)}
NAV_EVENT = {'start': (0, 5, 2, 0, 0), 'turn': (1, 1, 4, 3, 0), 'continue': (1, 1, 5, 2, 0), 'highway': (0, 3, 4, 2, 0),
             'uturn': (0, 0, 1, 5, 3), 'arrive': (5, 1, 2, 1, 0), 'any': (2, 1, 3, 3, 1)}


def pick(rng, weights):
    return rng.choices(range(len(PRESETS)), weights=weights)[0]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--seeds', default=str(DATA / 'style_clusters/preset_seeds.json'))
    ap.add_argument('--out', required=True)
    ap.add_argument('--paired', type=int, default=3000, help='items also rendered under two other presets')
    ap.add_argument('--seed', type=int, default=0)
    args = ap.parse_args()
    seeds = json.load(open(Path(args.seeds).expanduser()))
    rng = random.Random(args.seed)
    work = Path(args.work)
    by_item = {}
    for name in ('base', 'eval'):
        for line in open(work / 'manifests' / f'{name}.jsonl', encoding='utf-8'):
            r = json.loads(line)
            by_item.setdefault(r['id'], []).append(r)
    out = []

    def emit(rows, p):
        c = CLUSTER[PRESETS[p]]
        for r in rows:
            out.append({**r, 'utt': f"{r['utt']}_p{p}", 'preset': p, 'style': c, 'noise_seed': seeds[str(c)]['seed']})

    items = list(by_item.items())
    for item_id, rows in items:
        r = rows[0]
        ctx = next((t for t in (r.get('tags') or []) if t in NAV_EVENT), None)
        w = NAV_EVENT[ctx] if r['category'] == 'nav_glados' and ctx else BY_CATEGORY.get(r['category'], (1, 1, 1, 1, 1))
        emit(rows, pick(rng, w))
    eval_ids = {json.loads(l)['id'] for l in open(work / 'manifests' / 'eval.jsonl', encoding='utf-8')}
    first = {r['id']: r['preset'] for r in out}
    pool = [i for i, _ in items if i not in eval_ids]
    for item_id in rng.sample(pool, min(args.paired, len(pool))):
        rows = [r for r in by_item[item_id] if r['alpha'] == 1.0] or by_item[item_id][:1]
        for p in rng.sample([p for p in range(len(PRESETS)) if p != first[item_id]], 2):
            emit(rows, p)
    with open(args.out, 'w', encoding='utf-8') as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + '\n' for r in out)
    from collections import Counter
    print(f'{len(out)} rows; presets', dict(Counter(PRESETS[r['preset']] for r in out)))


if __name__ == '__main__':
    main()
