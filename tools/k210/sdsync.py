"""SD card on the Maix Dock via the fsd firmware (glados-k210/fsd) and tools/k210/k210d.py.

    python -m tools.k210.sdsync ls /MODELS
    python -m tools.k210.sdsync push LOCAL_DIR /MODELS     # skips files whose SHA-256 already matches
    python -m tools.k210.sdsync pull /OUT LOCAL_DIR
    python -m tools.k210.sdsync hash /MODELS/F0_SARC.KMD
    python -m tools.k210.sdsync rm /OUT/SPEED.BIN | mkdir /OUT/RUN1 | info

Names are FAT 8.3 (the firmware's FAT layer creates short names only): NAME.EXT, upper case.
The link runs at 1.5 Mbaud for transfers (`--baud`): at 2 Mbaud the CH340 drops board->host bytes.
"""
import argparse
import base64
import hashlib
import struct
import sys
from pathlib import Path

from tools.k210.client import call

LIST, CREATE, APPEND, CLOSE, READ, STAT, HASH, MKDIR, DELETE, INFO = range(0x10, 0x1A)
NOT_FOUND = 4
CHUNK = 32768


def op(code, addr=0, payload=b'', ok=(0,), timeout=10.0):
    r = call({'cmd': 'link', 'op': code, 'addr': addr, 'payload': base64.b64encode(payload).decode(), 'timeout': timeout})
    if 'error' in r:
        sys.exit(f'link error: {r["error"]}')
    data = base64.b64decode(r['data'])
    if r['status'] not in ok:
        sys.exit(f'op {code:#x} failed: status {r["status"]}: {data.decode(errors="replace")}')
    return r['status'], r['value'], data


def short_name(name):
    stem, _, ext = name.upper().partition('.')
    if not (1 <= len(stem) <= 8 and len(ext) <= 3) or any(c in stem + ext for c in ' "*+,/:;<=>?[\\]|'):
        sys.exit(f'{name}: not a FAT 8.3 name (NAME.EXT, max 8.3)')
    return stem + ('.' + ext if ext else '')


def ls(path):
    _, _, data = op(LIST, payload=path.encode())
    return [(n, int(sz), t == 'd') for n, sz, t in (l.split('\t') for l in data.decode().splitlines())]


def remote_hash(path):
    st, size, data = op(HASH, payload=path.encode(), ok=(0, NOT_FOUND), timeout=60)
    return (data.hex(), size) if st == 0 else (None, None)


def push_file(local, remote):
    data = Path(local).read_bytes()
    op(CREATE, payload=remote.encode())
    for i in range(0, len(data), CHUNK):
        op(APPEND, payload=data[i:i + CHUNK])
    _, size, _ = op(CLOSE)
    h, _ = remote_hash(remote)
    if h != hashlib.sha256(data).hexdigest():
        sys.exit(f'{remote}: hash mismatch after write')
    return size


READ_CHUNK = 16384  # CRC-checked + retried; at 2 Mbaud the CH340 drops board->host bytes, so --baud defaults to 1.5M


def read_chunk(remote, off, tries=4):
    for _ in range(tries):
        r = call({'cmd': 'link', 'op': READ, 'addr': off, 'timeout': 10.0,
                  'payload': base64.b64encode(struct.pack('<I', READ_CHUNK) + remote.encode()).decode()})
        if 'error' not in r:
            if r['status'] != 0:
                sys.exit(f'read {remote}: status {r["status"]}: {base64.b64decode(r["data"]).decode(errors="replace")}')
            return r['value'], base64.b64decode(r['data'])
    sys.exit(f'read {remote} at {off}: {r["error"]}')


def pull_file(remote, local):
    out, off = bytearray(), 0
    while True:
        size, data = read_chunk(remote, off)
        out += data; off += len(data)
        if off >= size or not data:
            break
    Path(local).write_bytes(out)
    return len(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('cmd', choices=['ls', 'push', 'pull', 'hash', 'rm', 'mkdir', 'info'])
    ap.add_argument('args', nargs='*')
    ap.add_argument('--baud', type=int, default=1_500_000, help='2 Mbaud loses bytes board->host (CH340); 1.5 Mbaud is clean')
    a = ap.parse_args()
    if a.baud != 115200:
        r = call({'cmd': 'baud', 'baud': a.baud})
        if 'error' in r:
            print('baud switch failed, staying at 115200:', r['error'])
    if a.cmd == 'ls':
        for n, sz, d in ls(a.args[0] if a.args else '/'):
            print(f'{n:12} {"<dir>" if d else sz:>10}')
    elif a.cmd == 'info':
        print(f'card {op(INFO)[1]} MiB')
    elif a.cmd == 'hash':
        print(*remote_hash(a.args[0]))
    elif a.cmd == 'rm':
        op(DELETE, payload=a.args[0].encode())
    elif a.cmd == 'mkdir':
        op(MKDIR, payload=a.args[0].encode())
    elif a.cmd == 'push':
        src, dst = Path(a.args[0]), a.args[1].rstrip('/')
        files = [src] if src.is_file() else sorted(p for p in src.iterdir() if p.is_file())
        op(MKDIR, payload=dst.encode())
        for f in files:
            remote = f'{dst}/{short_name(f.name)}'
            h, _ = remote_hash(remote)
            if h == hashlib.sha256(f.read_bytes()).hexdigest():
                print(f'= {remote} (unchanged)')
                continue
            print(f'> {remote} {push_file(f, remote)} bytes')
    elif a.cmd == 'pull':
        src, dst = a.args[0].rstrip('/'), Path(a.args[1])
        dst.mkdir(parents=True, exist_ok=True)
        for n, sz, d in ls(src):
            if not d:
                print(f'< {src}/{n} {pull_file(f"{src}/{n}", dst / n)} bytes')


if __name__ == '__main__':
    main()
