"""Teacher targets for student training, read from the corpus render.

Per utterance (corpus_work/render/feat/<utt>.npz): token ids, teacher durations
(600-sample = 25 ms frames per token), F0 and energy (one value per 300 samples).
This module converts them to a student frame rate (hop / sr): durations by
cumulative rounding (frames_from_teacher), F0/energy by linear interpolation on
frame centres. Voicing is F0 > 40 Hz (the teacher writes ~0 Hz when unvoiced).
"""
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

import numpy as np
import torch
from tools.student import packed

TEACHER_SR, TEACHER_DUR_HOP, TEACHER_F0_HOP = 24000, 600, 300
VOICED_HZ = 40.0


@dataclass
class Item:
    utt: str
    alpha: float              # speaking rate the teacher rendered at (durations scaled by 1/alpha)
    tokens: np.ndarray        # [L] int64
    dur: np.ndarray           # [L] teacher frames (25 ms)
    frames: np.ndarray        # [L] student frames
    log_f0: np.ndarray        # [T] (0 where unvoiced)
    voiced: np.ndarray        # [T] 0/1
    energy: np.ndarray        # [T]
    style: np.ndarray         # [256] the style the teacher rendered with (acoustic + prosodic)


def student_frames(dur: np.ndarray, sr: int, hop: int) -> np.ndarray:
    ratio = (TEACHER_DUR_HOP / TEACHER_SR) / (hop / sr)
    edges = np.round(np.cumsum(dur.astype(np.float64)) * ratio).astype(np.int64)
    return np.diff(edges, prepend=0)


# preset conditioning: the style input is the preset's cluster centre (a few fixed
# vectors, as at runtime), not the clip's own style vector, which is unique per clip and
# lets the model recognize training lines instead of learning (docs/SPEC.md, Style presets)
CENTROIDS: Optional[np.ndarray] = None


def use_preset_centroids(path) -> None:
    global CENTROIDS
    CENTROIDS = np.load(Path(path).expanduser())['centroids_full'].astype(np.float32)


def load_item(path: Path, sr: int, hop: int) -> Optional[Item]:
    z = packed.load(path)
    tokens, dur = z['tokens'].astype(np.int64), z['dur'].astype(np.int64)
    frames = student_frames(dur, sr, hop)
    T = int(frames.sum())
    if T < 4 or len(tokens) != len(dur):
        return None
    f0, en = z['f0'].astype(np.float64), z['energy'].astype(np.float64)
    src = (np.arange(len(f0)) + 0.5) * TEACHER_F0_HOP / TEACHER_SR
    dst = (np.arange(T) + 0.5) * hop / sr
    f0s, ens = np.interp(dst, src, f0), np.interp(dst, src, en)
    voiced = (f0s > VOICED_HZ).astype(np.float32)
    log_f0 = np.where(voiced > 0, np.log(np.maximum(f0s, VOICED_HZ)), 0.0).astype(np.float32)
    m = re.search(r'_a(\d{3})$', path.stem)
    alpha = int(m.group(1)) / 100 if m else 1.0
    if CENTROIDS is not None and 'style_cluster' in z:
        style = CENTROIDS[int(z['style_cluster'])]
    elif 'style_s' in z:
        style = np.concatenate([z['style_ref'], z['style_s']]).astype(np.float32)
    else:
        style = np.zeros(256, np.float32)
    return Item(path.stem, alpha, tokens, dur.astype(np.float32), frames, log_f0, voiced, ens.astype(np.float32), style)


def manifest_utts(manifests: List[Path]) -> List[str]:
    out = []
    for m in manifests:
        for line in open(m, encoding='utf-8'):
            out.append(json.loads(line)['utt'])
    return list(dict.fromkeys(out))


def load_split(render: Path, manifests: List[Path], keep: Optional[Path], sr: int, hop: int) -> List[Item]:
    utts = manifest_utts(manifests)
    if keep is not None and keep.exists():
        kept = set(keep.read_text().split())
        utts = [u for u in utts if u in kept]
    items = []
    for u in utts:
        p = render / 'feat' / f'{u}.npz'
        if packed.exists(p):
            it = load_item(p, sr, hop)
            if it is not None:
                items.append(it)
    return items


class Stats:
    """Energy normalization from the training set."""

    def __init__(self, items: List[Item]):
        e = np.concatenate([it.energy for it in items])
        self.e_mean, self.e_std = float(e.mean()), float(e.std() + 1e-6)

    def state(self):
        return {'e_mean': self.e_mean, 'e_std': self.e_std}


def collate(items: List[Item], stats: Stats):
    n, L, T = len(items), max(len(it.tokens) for it in items), max(int(it.frames.sum()) for it in items)
    b = {'tokens': torch.zeros(n, L, dtype=torch.long), 'tok_len': torch.zeros(n, dtype=torch.long),
         'log_dur': torch.zeros(n, L), 'frames': torch.zeros(n, L, dtype=torch.long),
         'log_f0': torch.zeros(n, T), 'voiced': torch.zeros(n, T), 'energy': torch.zeros(n, T),
         'frame_len': torch.zeros(n, dtype=torch.long),
         'style': torch.from_numpy(np.stack([it.style for it in items]))}
    for i, it in enumerate(items):
        l, t = len(it.tokens), int(it.frames.sum())
        b['tokens'][i, :l] = torch.from_numpy(it.tokens)
        b['tok_len'][i] = l
        # duration target at the normal rate: the 0.9/1.0/1.1 renders of a line are one target
        b['log_dur'][i, :l] = torch.log((torch.from_numpy(it.dur) * it.alpha).clamp(min=1))
        b['frames'][i, :l] = torch.from_numpy(it.frames)
        b['log_f0'][i, :t] = torch.from_numpy(it.log_f0)
        b['voiced'][i, :t] = torch.from_numpy(it.voiced)
        b['energy'][i, :t] = torch.from_numpy((it.energy - stats.e_mean) / stats.e_std)
        b['frame_len'][i] = t
    return b


def batches(items: List[Item], batch_frames: int, shuffle: bool, rng: np.random.Generator):
    """Length-bucketed batches capped by total frames (padding stays small)."""
    order = sorted(range(len(items)), key=lambda i: int(items[i].frames.sum()))
    out, cur, cur_max = [], [], 0
    for i in order:
        t = int(items[i].frames.sum())
        if cur and max(cur_max, t) * (len(cur) + 1) > batch_frames:
            out.append(cur)
            cur, cur_max = [], 0
        cur.append(i)
        cur_max = max(cur_max, t)
    if cur:
        out.append(cur)
    if shuffle:
        rng.shuffle(out)
    return out
