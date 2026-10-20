"""Host daemon for the Maix Dock (K210): owns /dev/ttyUSB0 so the board is never reset by a reopen.

Opening a CH340 port on Linux raises DTR/RTS, which the Dock wires to BOOT/RESET: every reopen reboots
the board into whatever is in flash, losing a RAM-loaded image. So one process holds the port:

    python -m tools.k210.k210d --sram firmware.bin        # ISP-load into SRAM, boot, then serve
    python -m tools.k210.k210d                            # attach to whatever is running (resets once)

Clients talk to it over a Unix socket (tools/k210/client.py): 'exec' runs a MicroPython snippet via raw
REPL (MaixPy bench only), 'log' returns the console output buffered since the last call. A reader thread
drains the port whenever no command holds it: the kernel's tty buffer is only ~4 KB, so a port nobody
reads drops console bytes (polling 'log' in a tight loop used to starve the old accept-timeout pump). Nothing here
writes the SPI flash (docs/HANDOFF-student.md, flash wear rule).
"""
import argparse
import base64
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
        self.log_base = 0                     # bytes trimmed off the front: offsets are absolute

    LOG_MAX, LOG_KEEP = 4 << 20, 1 << 20

    def _add(self, data):
        self.log += data
        if len(self.log) > self.LOG_MAX:
            drop = len(self.log) - self.LOG_KEEP
            del self.log[:drop]
            self.log_base += drop

    def log_end(self):
        return self.log_base + len(self.log)

    def log_since(self, pos):
        return bytes(self.log[max(0, pos - self.log_base):])

    def start_reader(self):
        """Drain the console in the background; commands take self.lock and read the port themselves."""
        def run():
            while True:
                try:
                    with self.lock:
                        self._add(self.s.read(max(1, self.s.in_waiting)))   # blocks <= the 50 ms timeout
                except serial.SerialException as e:
                    print('reader:', e, flush=True)
                    time.sleep(1)
                time.sleep(0.002)                    # let a waiting command take the lock
        threading.Thread(target=run, daemon=True, name='console').start()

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
        self.s.baudrate = 115200          # the boot ROM only talks at 115200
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

    # --- k210-link (boot2 / firmware), see glados-k210/k210-link -----------------------------------
    def link(self, cmd, addr=0, payload=b'', length=None, timeout=2.0):
        status, value, data = self.link_raw(cmd, addr, payload, length, timeout)
        if status != 0:
            raise RuntimeError(f'link cmd {cmd}: status {status}, value {value:#x}, {data[:200]!r}')
        return value, data

    def link_raw(self, cmd, addr=0, payload=b'', length=None, timeout=2.0):
        """One k210-link request -> (status, value, data); raises only on timeout / corrupt reply."""
        n = len(payload) if length is None else length
        crc = binascii.crc32(payload) & 0xFFFFFFFF
        self.s.write(b'\x5a\xa5' + struct.pack('<BBIII', cmd, 0, addr, n, crc) + payload)
        end, buf = time.time() + timeout, b''
        while time.time() < end:
            buf += self.s.read(max(1, self.s.in_waiting))
            i = buf.find(b'\xa5\x5a')
            if i >= 0 and len(buf) >= i + 16:
                status, rcmd, value, ln, rcrc = struct.unpack('<BBIII', buf[i + 2:i + 16])
                while len(buf) < i + 16 + ln and time.time() < end:
                    buf += self.s.read(max(1, self.s.in_waiting))
                data = buf[i + 16:i + 16 + ln]
                if len(data) != ln or binascii.crc32(data) & 0xFFFFFFFF != rcrc:
                    raise RuntimeError(f'link cmd {cmd}: corrupt reply ({len(data)}/{ln} bytes) raw {buf[i:].hex()}')
                return status, value, data
        raise TimeoutError(f'link cmd {cmd}: no reply')

    def fast_boot(self, boot2, image, baud=2_000_000, addr=0x80000000, chunk=16384):
        """ROM-load boot2 (slow, ~4 KB), switch to `baud`, write + verify `image`, jump."""
        self.sram_boot(boot2, addr=0x805F0000)
        if b'boot2 ready' not in self.until(b'boot2 ready', 3):
            raise RuntimeError('boot2 did not start')
        assert self.link(0)[0] == 0x4C4B0001
        self.link(4, baud); time.sleep(0.01)
        self.s.baudrate = baud; self.s.reset_input_buffer()
        self.link(0)
        t0, n = time.time(), len(image)
        for off in range(0, n, chunk):
            self.link(1, addr + off, image[off:off + chunk])
        dt = time.time() - t0
        crc = self.link(5, addr, length=n, timeout=5)[0]
        if crc != binascii.crc32(image) & 0xFFFFFFFF:
            raise RuntimeError('image CRC mismatch after load')
        print(f'boot2: {n} bytes at {baud} baud in {dt:.1f} s ({n / dt / 1024:.0f} KiB/s), CRC ok', flush=True)
        self.link(3, addr)
        self.s.baudrate = 115200          # boot2 waits 50 ms before jumping, so nothing is lost
        self.s.dtr = False

    # --- console -------------------------------------------------------------------------------------
    def pump(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self._add(self.s.read(4096))

    def until(self, tok, timeout):
        start, end = self.log_end(), time.time() + timeout
        while time.time() < end and tok not in self.log_since(start):
            self._add(self.s.read(4096))
        return self.log_since(start)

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
        conn, _ = srv.accept()
        # a client can vanish at any point (killed by `timeout`, Ctrl-C): drop it and keep serving
        try:
            with conn:
                conn.settimeout(None)
                line = conn.makefile().readline()
                if not line:
                    continue
                req = json.loads(line)
                try:
                    resp, end = handle(board, req, sent)
                except Exception as e:            # keep serving: a failed command must not drop the port
                    resp, end = {'error': f'{type(e).__name__}: {e}'}, None
                conn.sendall((json.dumps(resp) + '\n').encode())
                # only once delivered: a 'log' killed mid-call leaves its text for the next one
                if end is not None and req.get('cmd') in ('log', 'exec'):
                    sent = end
        except (OSError, ValueError) as e:      # BrokenPipe / reset, or a garbled request
            print('client dropped:', type(e).__name__, e, flush=True)


def handle(board, req, sent):
    """One daemon request -> (JSON-able reply, log position it covers); exceptions become errors in the
    caller. The position is taken under the lock: the reader thread appends as soon as it is released."""
    with board.lock:
        if req['cmd'] == 'exec':
            resp = board.exec_raw(req['code'], req.get('timeout', 30))
        elif req['cmd'] == 'log':
            out = board.log_since(sent)
            resp = {'out': out.decode(errors='replace')}
        elif req['cmd'] == 'link':
            try:
                st, val, data = board.link_raw(req['op'], req.get('addr', 0), base64.b64decode(req.get('payload', '')),
                                               timeout=req.get('timeout', 5.0))
                resp = {'status': st, 'value': val, 'data': base64.b64encode(data).decode()}
            except (TimeoutError, RuntimeError) as e:
                resp = {'error': str(e)}
        elif req['cmd'] == 'baud':
            try:
                board.link(4, req['baud']); time.sleep(0.01)
                board.s.baudrate = req['baud']; board.s.reset_input_buffer()
                board.link(0); resp = {'ok': True}
            except (TimeoutError, RuntimeError) as e:
                board.s.baudrate = 115200
                resp = {'error': str(e)}
        elif req['cmd'] == 'send':
            board.s.write(req['data'].encode('latin-1')); board.pump(req.get('wait', 0.3)); resp = {'ok': True}
        elif req['cmd'] == 'sram':
            if req.get('boot2'):
                board.fast_boot(open(req['boot2'], 'rb').read(), open(req['path'], 'rb').read(), req.get('baud', 2_000_000))
            else:
                board.sram_boot(open(req['path'], 'rb').read())
            board.pump(1); resp = {'ok': True}
        else:
            resp = {'error': 'unknown cmd'}
        return resp, board.log_end()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--port', default='/dev/ttyUSB0')
    ap.add_argument('--sram', help='firmware image to load into SRAM and boot (no flash write)')
    ap.add_argument('--boot2', help='with --sram: ROM-load this stage-2 loader first, then send the image fast')
    ap.add_argument('--baud', type=int, default=2_000_000, help='boot2 link rate')
    args = ap.parse_args()
    board = Board(args.port)
    if args.sram and args.boot2:
        board.fast_boot(open(args.boot2, 'rb').read(), open(args.sram, 'rb').read(), args.baud)
        board.pump(1)
    elif args.sram:
        board.sram_boot(open(args.sram, 'rb').read())
        board.pump(3)
    board.start_reader()
    serve(board)


if __name__ == '__main__':
    main()
