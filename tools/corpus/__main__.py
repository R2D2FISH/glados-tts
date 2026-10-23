"""Distillation corpus builder.

    python -m corpus fetch    --regions hawaii,utah_slc     # Geofabrik downloads
    python -m corpus harvest  --regions hawaii               # names, lexicon, endpoints
    python -m corpus tiles    --regions hawaii               # Valhalla tiles
    python -m corpus routes   --regions hawaii [--n 500]     # sample routes
    python -m corpus osm      --regions hawaii               # fetch+harvest+tiles+routes
    python -m corpus prose-llm --batches 50                  # optional: Claude-written prose (via Claude Code)
    python -m corpus build    --profiles eval,tiny,small,general
    python -m corpus render   --manifest corpus_work/manifests/tiny.jsonl --model models/glados-new.pt
    python -m corpus say "In 0.3 mi, turn L onto Kalanianaʻole Hwy" --nav

--regions all selects every region in config/regions.yaml. Work files go to
--work (default ./corpus_work). A local .pbf can stand in for a download:
put it at <work>/osm/<pbf name> or pass --pbf-dir.
"""
import argparse
import json
import sys
from pathlib import Path

import numpy as np
import yaml

from tools.corpus import build as build_mod
from tools.corpus.build import CONFIG


def _regions(args):
    cfg = yaml.safe_load(open(args.regions_config))
    regions = cfg['regions']
    if args.regions in (None, '', 'all'):
        names = list(regions)
    else:
        names = [r.strip() for r in args.regions.split(',')]
        missing = [r for r in names if r not in regions]
        if missing:
            sys.exit(f'unknown regions: {missing}; see {args.regions_config}')
    return cfg, {r: regions[r] for r in names}


def _pbf(args, cfg, region_cfg):
    return Path(args.pbf_dir or Path(args.work) / 'osm') / region_cfg['pbf']


def cmd_fetch(args):
    from tools.corpus.osm import download
    cfg, regions = _regions(args)
    for pbf in sorted({r['pbf'] for r in regions.values()}):
        download(f"{cfg['geofabrik']}/{pbf}", Path(args.pbf_dir or Path(args.work) / 'osm') / pbf, force=args.force)


def cmd_harvest(args):
    from tools.corpus.osm import harvest
    cfg, regions = _regions(args)
    for name, r in regions.items():
        harvest(_pbf(args, cfg, r), Path(args.work) / 'regions' / name, bbox=r.get('bbox'),
                seed=args.seed, hawaiian=bool(r.get('hawaiian')))


def cmd_tiles(args):
    from tools.corpus.routes import build_tiles
    cfg, regions = _regions(args)
    built = {}
    for name, r in regions.items():
        # regions cut from the same state share one tile set
        tile_dir = Path(args.work) / 'tiles' / Path(r['pbf']).name.replace('-latest.osm.pbf', '')
        if tile_dir not in built:
            build_tiles(_pbf(args, cfg, r), tile_dir, force=args.force)
            built[tile_dir] = True


def cmd_routes(args):
    from tools.corpus.routes import build_tiles, sample_routes
    cfg, regions = _regions(args)
    for name, r in regions.items():
        rdir = Path(args.work) / 'regions' / name
        tile_dir = Path(args.work) / 'tiles' / Path(r['pbf']).name.replace('-latest.osm.pbf', '')
        cfg_path = build_tiles(_pbf(args, cfg, r), tile_dir)
        endpoints = json.load(open(rdir / 'endpoints.json'))
        n = args.n or r.get('routes', 300)
        total = sample_routes(cfg_path, endpoints, n, rdir / 'routes.jsonl', seed=args.seed,
                              max_km=r.get('max_km', 150))
        print(f'{name}: {total} routes')


def cmd_osm(args):
    cmd_fetch(args)
    cmd_harvest(args)
    cmd_tiles(args)
    cmd_routes(args)


def cmd_prose_llm(args):
    from tools.corpus.prose_llm import generate
    path = generate(Path(args.work) / 'prose', batches=args.batches, per_batch=args.per_batch, seed=args.seed,
                    backend=args.backend, model=args.model, jobs=args.jobs, mode=args.mode, work=Path(args.work))
    print(f'wrote {path}')


def cmd_build(args):
    _, regions = _regions(args)
    report = build_mod.build(Path(args.work), [p.strip() for p in args.profiles.split(',')], regions,
                             extra_dirs=[Path(d) for d in args.extra_dir], seed=args.seed,
                             profiles_cfg=Path(args.profiles_config), alphabet=args.alphabet)
    for section, cats in report.items():
        tot_h = sum(c['hours'] for c in cats.values())
        tot_n = sum(c['items'] for c in cats.values())
        print(f'\n[{section}]  {tot_n} items, {tot_h:.1f} h')
        for c, v in cats.items():
            print(f'  {c:16} {v["items"]:7d}  {v["hours"]:6.2f} h')


def cmd_render(args):
    from tools.corpus.teacher import render, render_styletts2
    manifest = Path(args.manifest)
    # one shared folder: profiles overlap (base_small is mostly base), and render skips
    # utterances already there, so each line is rendered once; manifests say which go where
    out = Path(args.out or Path(args.work) / 'render')
    if args.teacher == 'styletts2':
        from tools.corpus.prosody import Shape
        shape = Shape(haw=args.haw_scale, prev=args.prev_scale, after=args.after_gap,
                      vowel_after_break=args.okina_vowel, min_syllables=args.haw_min_syllables)
        lex = sorted(Path(args.work).glob('regions/*/hawaiian_lexicon.tsv'))
        n = render_styletts2(manifest, out, args.checkpoint, args.config, args.ref, repo=args.repo,
                             shard=args.shard, device=args.device, limit=args.limit, seed=args.seed,
                             shape=shape, lexicons=lex, alpha=args.alpha, beta=args.beta, fixed_noise=args.fixed_noise,
                             styles=np.load(args.styles)['centroids_full'] if args.styles else None,
                             prosody_only=args.prosody_only)
    else:
        n = render(manifest, out, Path(args.model), Path(args.vocoder), Path(args.emb),
                   shard=args.shard, device=args.device, limit=args.limit)
    print(f'rendered {n} utterances into {out}')


def cmd_say(args):
    from tools.corpus.frontend import Frontend
    lex = sorted(Path(args.work).glob('regions/*/hawaiian_lexicon.tsv'))
    fe = Frontend(alphabet=args.alphabet, lexicons=lex)
    print('spoken:  ', fe.spoken(args.text, args.nav))
    print('phonemes:', fe(args.text, args.nav))


def main(argv=None):
    ap = argparse.ArgumentParser(prog='python -m tools.corpus', description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--work', default='corpus_work')
    ap.add_argument('--regions-config', default=str(CONFIG / 'regions.yaml'))
    ap.add_argument('--profiles-config', default=str(CONFIG / 'profiles.yaml'))
    ap.add_argument('--seed', type=int, default=0)
    sub = ap.add_subparsers(dest='cmd', required=True)

    def region_cmd(name, fn, help):
        p = sub.add_parser(name, help=help)
        p.add_argument('--regions', default='hawaii')
        p.add_argument('--pbf-dir')
        p.add_argument('--force', action='store_true')
        p.set_defaults(fn=fn)
        return p

    region_cmd('fetch', cmd_fetch, 'download Geofabrik extracts')
    region_cmd('harvest', cmd_harvest, 'harvest names, Hawaiian lexicon and route endpoints')
    region_cmd('tiles', cmd_tiles, 'build Valhalla tiles')
    region_cmd('routes', cmd_routes, 'sample routes').add_argument('--n', type=int)
    region_cmd('osm', cmd_osm, 'fetch + harvest + tiles + routes').add_argument('--n', type=int)

    p = sub.add_parser('prose-llm', help='generate original text with Claude (Claude Code or the API)')
    p.add_argument('--mode', default='glados',
                   choices=['glados', 'home', 'agent', 'internet', 'nav-asides', 'nav-rewrite',
                            'hard-text', 'simple', 'vocoder-stress'],
                   help='what to write (see tools/corpus/prose_llm.py)')
    p.add_argument('--backend', choices=['claude-code', 'api'], default='claude-code')
    p.add_argument('--model', help='default: claude-sonnet-5-5 (claude-code), claude-opus-5-5 (api)')
    p.add_argument('--batches', type=int, default=20)
    p.add_argument('--per-batch', type=int, default=80, help='more lines per call amortizes the fixed prompt')
    p.add_argument('--jobs', type=int, default=2, help='batches in flight at once')
    p.set_defaults(fn=cmd_prose_llm)

    p = sub.add_parser('build', help='assemble pool and write profile manifests')
    p.add_argument('--profiles', default='eval,base,base_small,ft_nav,ft_home,ft_agent')
    p.add_argument('--regions', default='all')
    p.add_argument('--extra-dir', action='append', default=[],
                   help='more text: curated files ("# category: X" header) or plain books')
    p.add_argument('--alphabet', choices=['espeak', 'dp'], default='espeak',
                   help='espeak: the StyleTTS2 teacher; dp: the old ForwardTacotron')
    p.set_defaults(fn=cmd_build)

    p = sub.add_parser('render', help='render a manifest with the teacher model')
    p.add_argument('--manifest', required=True)
    p.add_argument('--out')
    p.add_argument('--teacher', choices=['styletts2', 'forwardtacotron'], default='styletts2')
    p.add_argument('--repo', default='../StyleTTS2', help='styletts2: its checkout (paths below are relative to it)')
    p.add_argument('--config', default='Models/GLaDOS/config.yml')
    p.add_argument('--checkpoint', default='Models/GLaDOS/epoch_2nd_00079.pth', help='styletts2: epoch 80')
    p.add_argument('--ref', default=str(Path('corpus/refs_p2').resolve()),
                   help='styletts2: reference wav or folder whose style vectors are averaged')
    p.add_argument('--alpha', type=float, default=0.0, help='styletts2: timbre mixing with the sampled style (0 = frozen to the reference)')
    p.add_argument('--beta', type=float, default=0.7, help='styletts2: prosody mixing with the sampled style')
    p.add_argument('--fixed-noise', type=int, help='styletts2: reset the diffusion noise to this seed for every utterance')
    p.add_argument('--styles', help="styletts2: npz with 'centroids_full' [k, 256]; rows with a 'style' index use it")
    p.add_argument('--prosody-only', action='store_true', help='styletts2: features only (durations, F0, energy, style), no audio')
    p.add_argument('--haw-scale', type=float, default=1.15, help='styletts2: Hawaiian word durations')
    p.add_argument('--prev-scale', type=float, default=0.9, help='styletts2: the word before a Hawaiian name')
    p.add_argument('--after-gap', type=float, default=0.6, help='styletts2: word boundary after one (smaller = shorter)')
    p.add_argument('--okina-vowel', type=float, default=1.7, help='styletts2: vowel after an ʻokina break')
    p.add_argument('--haw-min-syllables', type=int, default=0, help='styletts2: only shape names this long')
    p.add_argument('--model', default='models/glados-new.pt', help='forwardtacotron only, as are the next two')
    p.add_argument('--vocoder', default='models/vocoder-gpu.pt')
    p.add_argument('--emb', default='models/emb/glados_p2.pt')
    p.add_argument('--shard', default='0/1')
    p.add_argument('--device', default='auto')
    p.add_argument('--limit', type=int, default=0)
    p.set_defaults(fn=cmd_render)

    p = sub.add_parser('say', help='show normalization and phonemes for a line')
    p.add_argument('text')
    p.add_argument('--nav', action='store_true')
    p.add_argument('--alphabet', choices=['espeak', 'dp'], default='espeak')
    p.set_defaults(fn=cmd_say)

    args = ap.parse_args(argv)
    args.fn(args)


if __name__ == '__main__':
    main()
