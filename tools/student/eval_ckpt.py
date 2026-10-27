"""Validation metrics (incl. spread/diversity) for a stage-1 checkpoint:  eval_ckpt.py ckpt.pt"""
import sys
from pathlib import Path

import torch

from tools.student.data import Stats, load_split, use_preset_centroids
from tools.student.model import POS_CH, STYLE_CH, F0Net, PhonemeNet, StyleProj
from tools.student.train_predictors import evaluate
from tools.paths import fix


def main():
    ck = torch.load(Path(sys.argv[1]).expanduser(), map_location='cuda', weights_only=False)
    cfg = ck['config']
    if cfg.get('preset_centroids'):
        use_preset_centroids(cfg['preset_centroids'])
    work = Path(fix(cfg['work']))
    kept = Path(fix(cfg['out'])).expanduser() / 'keep_all.txt'
    val = load_split(work / 'render', [work / 'manifests' / f"{cfg['val']}.jsonl"], kept, cfg['sr'], cfg['hop'])
    stats = Stats.__new__(Stats); stats.e_mean, stats.e_std = cfg['stats']['e_mean'], cfg['stats']['e_std']
    phon = PhonemeNet(noise_dim=cfg.get('noise', 0)).cuda()
    f0net = F0Net(block=cfg['block'], style_ch=STYLE_CH if cfg['style'] else 0, pos_ch=POS_CH if cfg.get('pos') else 0).cuda()
    film = dict(film_f0=(len(f0net.blocks), f0net.inp.out_channels), film_dur=(len(phon.dur), phon.dur_in.out_channels)) if cfg.get('film') else {}
    sproj = StyleProj(**film).cuda() if cfg['style'] else None
    phon.load_state_dict(ck['phoneme']); f0net.load_state_dict(ck['f0'])
    if sproj: sproj.load_state_dict(ck['style_proj'])
    v = evaluate(phon, f0net, val, stats, 'cuda', cfg['batch_frames'], sproj)
    print(f"{sys.argv[1]} (epoch {ck['epoch']}): " + ' '.join(f'{k} {x:.3f}' for k, x in v.items() if not k.startswith('loss')))


if __name__ == '__main__':
    main()
