"""Does the board's speech match the host's? (F0Net readout NaNs used to spoil ~2 pieces in 38: the "braaa" buzz)
    python -m tools.k210.captest OUT_DIR [--pieces 38] [--port /dev/ttyUSB2]

SRAM images only, no flash write. ttsrun captures the first N pieces of BOOK.TXT to /TTS/Snnn.RAW, so THE SPEAKER STAYS SILENT
during the run; the amp is only connected and idle. The pieces are then pulled and compared with host renders (cap_compare).
"""
import argparse
import glob
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from tools.k210 import sdsync
from tools.k210.client import call
from tools.k210.k210d import SOCK

FW = Path(__file__).resolve().parents[3] / 'glados-k210/target'
BAUD = 1_500_000
STALL = 180  # s without console output: the board has hung


def boot(name):
    r = call({'cmd': 'sram', 'path': str(FW / name), 'boot2': str(FW / 'boot2.bin')})
    if 'error' in r:
        sys.exit(f'loading {name}: {r["error"]}')


def fsd():
    boot('fsd.bin')
    r = call({'cmd': 'baud', 'baud': BAUD})
    if 'error' in r:
        sys.exit(f'baud switch: {r["error"]}')


def capture(n, image='ttsrun.bin'):
    """Run ttsrun until it has captured n pieces. Returns the console log; a hang or panic is a failure of the test itself."""
    call({'cmd': 'log'})
    boot(image)
    log, last = '', time.time()
    while f'captured {n} pieces' not in log:
        out = call({'cmd': 'log'}).get('out', '')
        if out:
            log += out
            last = time.time()
            print(out, end='', flush=True)
        if re.search(r'panic|trap', log, re.I):
            sys.exit('FAIL: the board crashed during capture')
        if time.time() - last > STALL:
            sys.exit(f'FAIL: no console output for {STALL} s (hung?)')
        time.sleep(1)
    return log


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('out')
    ap.add_argument('--pieces', type=int, default=38)
    ap.add_argument('--port')
    ap.add_argument('--image', default='ttsrun.bin', help='a debug build of ttsrun in glados-k210/target')
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    port = a.port or sorted(glob.glob('/dev/ttyUSB*'))[0]
    try:
        socket.socket(socket.AF_UNIX).connect(SOCK)
        sys.exit('a k210d is already running: stop it first')
    except OSError:
        pass
    d = subprocess.Popen([sys.executable, '-m', 'tools.k210.k210d', '--port', port, '--boot2', str(FW / 'boot2.bin'), '--sram', str(FW / 'fsd.bin')])
    try:
        for _ in range(60):
            try:
                socket.socket(socket.AF_UNIX).connect(SOCK)
                break
            except OSError:
                time.sleep(1)
        call({'cmd': 'baud', 'baud': BAUD})
        # the card: capture mode on, no stale pieces to pull if the run dies
        with tempfile.NamedTemporaryFile() as f:
            f.write(str(a.pieces).encode()); f.flush()
            sdsync.push_file(f.name, '/TTS/CAPTURE.TXT')
        for name, _, _ in sdsync.ls('/TTS'):
            if re.fullmatch(r'S\d{3}\.RAW', name):
                sdsync.op(sdsync.DELETE, payload=f'/TTS/{name}'.encode())
        sdsync.pull_file('/TTS/BOOK.TXT', out / 'BOOK.TXT')

        (out / 'console.log').write_text(capture(a.pieces, a.image))

        fsd()
        for i in range(a.pieces):
            sdsync.pull_file(f'/TTS/S{i:03d}.RAW', out / f'S{i:03d}.RAW')
    finally:
        d.terminate()

    r = subprocess.run([sys.executable, '-m', 'tools.k210.cap_compare', str(out), str(out / 'BOOK.TXT'), str(a.pieces)],
                       capture_output=True, text=True)
    print(r.stdout, r.stderr if r.returncode else '')
    if r.returncode:
        sys.exit('FAIL: cap_compare did not run')
    lines = [l for l in r.stdout.splitlines() if re.match(r'\s*\d+ ', l)]
    meds = [(l, re.search(r'median dist ([\d.]+)', l)) for l in lines]
    bad = [l for l, m in meds if not m or float(m[1]) > 0.8]  # healthy pieces reach 0.69, bad ones start at 0.94
    print(f'{len(bad)} / {len(lines)} corrupted (median dist > 0.8)')
    print('\n'.join(bad))
    sys.exit(1 if bad or len(lines) != a.pieces else 0)


if __name__ == '__main__':
    main()
