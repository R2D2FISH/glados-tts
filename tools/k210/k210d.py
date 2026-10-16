"""Host daemon for the Maix Dock (K210): owns /dev/ttyUSB0 so the board is never reset by a reopen.

Opening a CH340 port on Linux raises DTR/RTS, which the Dock wires to BOOT/RESET: every reopen reboots
the board into whatever is in flash, losing a RAM-loaded image. So one process holds the port:

    python -m tools.k210.k210d --sram firmware.bin        # ISP-load into SRAM, boot, then serve
    python -m tools.k210.k210d                            # attach to whatever is running (resets once)

Clients talk to it over a Unix socket (tools/k210/client.py): 'exec' runs a MicroPython snippet via raw
REPL (MaixPy bench only), 'log' returns the console output buffered since the last call. Nothing here
writes the SPI flash (docs/HANDOFF-student.md, flash wear rule).
"""
import argparse
import binascii
import json
import os
import socket
import struct
import threading
import time

import serial

SOCK = os.path.expanduser('~/.cache/k210d.sock')


class Board:
    def __init__(self, port, baud=115200):
        self.s = serial.Serial()
        self.s.port, self.s.baudrate, self.s.timeout = port, baud, 0.05
        self.s.dtr = self.s.rts = False
        self.s.open()
        self.lock = threading.Lock()
        self.log = bytearray()

    # --- K210 boot ROM ISP (SLIP frames: op u16, reason u16, crc32 u32, payload) -------------------
    def _lines(self, dtr, rts, wait=0.1):
        self.s.dtr, self.s.rts = dtr, rts
        time.sleep(wait)

    def reset(self, isp):
        """Dock: RTS -> RESET, DTR -> IO16 (BOOT). isp=True holds IO16 low through reset."""
        self._lines(False, False)
        self._lines(False, True)
        self._lines(isp, False)

    def _send(self, op, payload):
        body = struct.pack('<I', binascii.crc32(payload) & 0xFFFFFFFF) + payload
        pkt = struct.pack('<HH', op, 0) + body
        self.s.write(b'\xc0' + pkt.replace(b'\xdb', b'\xdb\xdd').replace(b'\xc0', b'\xdb\xdc') + b'\xc0')

    def _recv(self, timeout=1.0):
        end, buf, started = time.time() + timeout, b'', False
        while time.time() < end:
            c = self.s.read(1)
            if not c:
                continue
            if c == b'\xc0':
                if started and buf:
                    return buf.replace(b'\xdb\xdc', b'\xc0').replace(b'\xdb\xdd', b'\xdb')
                started, buf = True, b''
            elif started:
                buf += c
        raise TimeoutError('no ISP response')

    def isp_ok(self, timeout=1.0):
        r = self._recv(timeout)
        return len(r) >= 2 and r[1] == 0xE0          # ISP_RET_OK

    def enter_isp(self, tries=5):
        for _ in range(tries):
            self.reset(isp=True)
            self.s.reset_input_buffer()
            self.s.write(b'\xc0\xc2' + b'\x00' * 11 + b'\xc0')     # ISP_NOP greeting
            try:
                if self.isp_ok(0.5):
                    return
            except TimeoutError:
                pass
        raise RuntimeError('board did not enter ISP mode')

    def sram_boot(self, image, addr=0x80000000, chunk=1024):
        self.enter_isp()
        t0, n = time.time(), len(image)
        for off in range(0, n, chunk):
            part = image[off:off + chunk]
            for attempt in range(5):
                self._send(0xC3, struct.pack('<II', addr + off, len(part)) + part)   # ISP_MEMORY_WRITE
                try:
                    if self.isp_ok():
                        break
                except TimeoutError:
                    pass
            else:
                raise RuntimeError(f'write failed at {off:#x}')
            if off % (64 * chunk) == 0:
                print(f'  sram {off * 100 // n:3d}%  {off / max(time.time() - t0, 1e-3) / 1024:.1f} KiB/s', flush=True)
        self._send(0xC5, struct.pack('<II', addr, 0))                                # ISP_MEMORY_BOOT
        self.s.write(b''); self.s.flush()
        self.s.dtr = False          # release IO16 (BOOT) at once, or MaixPy sees it low and enters test mode
        print(f'booted {n} bytes from {addr:#x} in {time.time() - t0:.0f} s', flush=True)

    # --- console -------------------------------------------------------------------------------------
    def pump(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self.log += self.s.read(4096)

    def until(self, tok, timeout):
        start, end = len(self.log), time.time() + timeout
        while time.time() < end and tok not in self.log[start:]:
            self.log += self.s.read(4096)
        return bytes(self.log[start:])

    def exec_raw(self, code, timeout=30):
        self.s.write(b'\r\x03\x03'); self.pump(0.3)
        self.s.write(b'\x01')
        if b'raw REPL' not in self.until(b'raw REPL; CTRL-B to exit\r\n>', 3):
            return {'error': 'no raw REPL', 'tail': bytes(self.log[-400:]).decode(errors='replace')}
        data = code.encode()
        for i in range(0, len(data), 256):
            self.s.write(data[i:i + 256]); time.sleep(0.02)
        self.s.write(b'\x04')
        r = self.until(b'\x04>', timeout)
        parts = r.split(b'OK', 1)[-1].split(b'\x04')
        self.s.write(b'\x02'); self.pump(0.2)
        return {'out': parts[0].decode(errors='replace'),
                'err': parts[1].decode(errors='replace') if len(parts) > 1 else 'timeout'}


def serve(board):
    try:
        os.unlink(SOCK)
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(SOCK), exist_ok=True)
    srv = socket.socket(socket.AF_UNIX); srv.bind(SOCK); srv.listen(1)
    print('serving on', SOCK, flush=True)
    sent = 0
    while True:
        srv.settimeout(0.2)
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            with board.lock:
                board.pump(0.05)                      # keep draining the console
            continue
        with conn:
            conn.settimeout(None)
            req = json.loads(conn.makefile().readline())
            with board.lock:
                if req['cmd'] == 'exec':
                    resp = board.exec_raw(req['code'], req.get('timeout', 30))
                elif req['cmd'] == 'log':
                    resp = {'out': bytes(board.log[sent:]).decode(errors='replace')}
                    sent = len(board.log)
                elif req['cmd'] == 'send':
                    board.s.write(req['data'].encode('latin-1')); board.pump(req.get('wait', 0.3)); resp = {'ok': True}
                elif req['cmd'] == 'sram':
                    board.sram_boot(open(req['path'], 'rb').read()); board.pump(2); resp = {'ok': True}
                else:
                    resp = {'error': 'unknown cmd'}
                if req['cmd'] == 'exec':
                    sent = len(board.log)      # exec returns its own output
            conn.sendall((json.dumps(resp) + '\n').encode())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--port', default='/dev/ttyUSB0')
    ap.add_argument('--sram', help='firmware image to load into SRAM and boot (no flash write)')
    args = ap.parse_args()
    board = Board(args.port)
    if args.sram:
        board.sram_boot(open(args.sram, 'rb').read())
        board.pump(3)
    serve(board)


if __name__ == '__main__':
    main()
