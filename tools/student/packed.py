"""Finished per-utterance directories (render/feat, render/wav, teacher_latents, f0_refined...) packed into one file.

`DIR/` -> `DIR.pack/{data.bin,index.npz}`: every file's bytes back to back (wavs as FLAC, lossless), plus
names / offsets / lengths. Readers go through exists / load / read_wav, which take the old per-file path and use
the file if it is there, else the pack next to its directory, so packed and unpacked trees both work.

    python -m tools.student.packed pack DIR [DIR ...] [--rm]     # --rm deletes the originals after a full check
    python -m tools.student.packed unpack DIR.pack
"""
import argparse
import io
import os
import shutil
import sys
from multiprocessing import Pool
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.io import wavfile

_packs = {}


class Pack:
    def __init__(self, d: Path):
        z = np.load(d / 'index.npz')
        self.off, self.len = z['off'], z['len']
        self.idx = {n: i for i, n in enumerate(z['names'].tolist())}
        self.data = np.memmap(d / 'data.bin', dtype=np.uint8, mode='r') if self.len.sum() else np.zeros(0, np.uint8)

    def get(self, name: str) -> bytes:
        i = self.idx[name]
        return bytes(self.data[self.off[i]:self.off[i] + self.len[i]])


def _pack_for(path: Path):
    d = path.parent.with_name(path.parent.name + '.pack')
    if d not in _packs:
        _packs[d] = Pack(d) if (d / 'index.npz').exists() else None
    p = _packs[d]
    return p if p is not None and path.name in p.idx else None


def exists(path) -> bool:
    path = Path(path)
    return path.exists() or _pack_for(path) is not None


def read_bytes(path) -> bytes:
    path = Path(path)
    if path.exists():
        return path.read_bytes()
    p = _pack_for(path)
    if p is None:
        raise FileNotFoundError(path)
    return p.get(path.name)


def load(path, **kw):
    """np.load for a .npy / .npz that may live in a pack."""
    path = Path(path)
    return np.load(path, **kw) if path.exists() else np.load(io.BytesIO(read_bytes(path)), **kw)


def read_wav(path):
    """scipy.io.wavfile.read for a 16-bit wav that may live in a pack (stored there as FLAC): (sr, int16 samples)."""
    path = Path(path)
    if path.exists():
        return wavfile.read(path)
    y, sr = sf.read(io.BytesIO(read_bytes(path)), dtype='int16')
    return sr, y


def wav_bytes(path) -> bytes:
    """The file's bytes as a .wav (re-encoded from the pack's FLAC)."""
    path = Path(path)
    if path.exists():
        return path.read_bytes()
    sr, y = read_wav(path)
    b = io.BytesIO(); wavfile.write(b, sr, y)
    return b.getvalue()


def _encode(f: Path) -> bytes:
    if f.suffix != '.wav':
        return f.read_bytes()
    sr, y = wavfile.read(f)
    assert y.dtype == np.int16, f'{f}: {y.dtype} (only 16-bit PCM packs as FLAC)'
    b = io.BytesIO(); sf.write(b, y, sr, format='FLAC', subtype='PCM_16')
    return b.getvalue()


def _check(a):
    f, b = a
    if f.suffix != '.wav':
        return f.read_bytes() == b
    sr, y = wavfile.read(f)
    y2, sr2 = sf.read(io.BytesIO(b), dtype='int16')
    return sr == sr2 and y.shape == y2.shape and np.array_equal(y, y2)


def pack(d: Path, rm: bool, workers: int):
    d = d.expanduser().resolve()
    out = d.with_name(d.name + '.pack')
    files = sorted(p for p in d.iterdir() if p.is_file())
    assert not any(p.is_dir() for p in d.iterdir()), f'{d} has subdirectories; pack those separately'
    tmp = out.with_name(out.name + '.tmp'); shutil.rmtree(tmp, ignore_errors=True); tmp.mkdir()
    off, lens = np.zeros(len(files), np.int64), np.zeros(len(files), np.int64)
    pos = 0
    with Pool(workers) as pool, open(tmp / 'data.bin', 'wb') as fo:
        for i, b in enumerate(pool.imap(_encode, files, chunksize=64)):
            fo.write(b); off[i], lens[i] = pos, len(b); pos += len(b)
            if i % 20000 == 0:
                print(f'  {d.name}: {i} / {len(files)}', flush=True)
    np.savez(tmp / 'index.npz', names=np.array([f.name for f in files]), off=off, len=lens)
    shutil.rmtree(out, ignore_errors=True); os.replace(tmp, out)
    _packs.pop(out, None)
    p = Pack(out)
    with Pool(workers) as pool:
        ok = all(pool.imap(_check, ((f, p.get(f.name)) for f in files), chunksize=64))
    src = sum(f.stat().st_size for f in files)
    print(f'{d}: {len(files)} files, {src / 1e9:.2f} -> {pos / 1e9:.2f} GB, check {"OK" if ok else "FAILED"}', flush=True)
    if not ok:
        sys.exit(f'{d}: pack does not match the originals; originals kept')
    if rm:
        shutil.rmtree(d)


def unpack(out: Path):
    out = out.expanduser().resolve()
    d = out.with_name(out.name[:-len('.pack')]); d.mkdir(exist_ok=True)
    for n in Pack(out).idx:
        (d / n).write_bytes(wav_bytes(d / n) if n.endswith('.wav') else read_bytes(d / n))
    print(f'{out} -> {d}')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('cmd', choices=['pack', 'unpack'])
    ap.add_argument('dirs', nargs='+')
    ap.add_argument('--rm', action='store_true', help='pack: delete the original directory once the pack checks out')
    ap.add_argument('--workers', type=int, default=8)
    args = ap.parse_args()
    for d in args.dirs:
        pack(Path(d), args.rm, args.workers) if args.cmd == 'pack' else unpack(Path(d))


if __name__ == '__main__':
    main()
