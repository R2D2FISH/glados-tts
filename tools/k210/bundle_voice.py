"""Pack a voice's card files into one WTB1 bundle (voice/glados.bin), or unpack one.

The card files come from tts_export.py (the board's set: G2P.BIN, PHONW.BIN, TUNEG.BIN, DECQ.BIN, HEAD8.BIN, ...)
plus web_export.py (the native backend's WF0P<c>.BIN, WF0L<c>.BIN, WDEC.BIN, MELO.BIN). The engines (webtts, the
Wyoming server, the CLI) read the bundle; the board reads the files from its SD card.

Format (engine/apple/src/voice.rs unbundle): b'WTB1', u32 count, then per file: u32 name length, name, u32 size,
bytes, zero-padded so the next entry starts at a multiple of 8 from the start of the bundle. Little endian.

    python -m tools.k210.bundle_voice pack CARD_DIR voice/glados.bin
    python -m tools.k210.bundle_voice unpack voice/glados.bin OUT_DIR
    python -m tools.k210.bundle_voice list voice/glados.bin
"""
import argparse
import struct
import sys
from pathlib import Path

MAGIC = b'WTB1'


def pack(files):
    """files: [(name, bytes)] in bundle order."""
    out = bytearray(MAGIC + struct.pack('<I', len(files)))
    for name, data in files:
        nb = name.encode()
        out += struct.pack('<I', len(nb)) + nb + struct.pack('<I', len(data)) + data
        out += b'\0' * (-len(out) % 8)
    return bytes(out)


def unpack(b):
    if b[:4] != MAGIC:
        raise ValueError('not a WTB1 voice bundle')
    (n,) = struct.unpack_from('<I', b, 4)
    o, files = 8, []
    for _ in range(n):
        (nl,) = struct.unpack_from('<I', b, o)
        name = b[o + 4:o + 4 + nl].decode()
        o += 4 + nl
        (sz,) = struct.unpack_from('<I', b, o)
        files.append((name, b[o + 4:o + 4 + sz]))
        o = -(-(o + 4 + sz) // 8) * 8
    return files


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('pack')
    p.add_argument('card_dir')
    p.add_argument('out')
    p = sub.add_parser('unpack')
    p.add_argument('bundle')
    p.add_argument('out_dir')
    p = sub.add_parser('list')
    p.add_argument('bundle')
    a = ap.parse_args()
    if a.cmd == 'pack':
        names = sorted(f.name for f in Path(a.card_dir).iterdir() if f.is_file() and f.name.isupper())
        need = {'G2P.BIN', 'WDEC.BIN', 'HEAD8.BIN', 'PHONW.BIN', 'TUNEG.BIN', 'DECQ.BIN'}
        if missing := need - set(names):
            sys.exit(f'{a.card_dir}: missing {", ".join(sorted(missing))} (run tts_export.py and web_export.py)')
        b = pack([(n, (Path(a.card_dir) / n).read_bytes()) for n in names])
        Path(a.out).write_bytes(b)
        print(f'{a.out}: {len(names)} files, {len(b)} bytes')
    elif a.cmd == 'unpack':
        out = Path(a.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        for name, data in unpack(Path(a.bundle).read_bytes()):
            (out / name).write_bytes(data)
    else:
        for name, data in unpack(Path(a.bundle).read_bytes()):
            print(f'{len(data):>10}  {name}')


if __name__ == '__main__':
    main()
