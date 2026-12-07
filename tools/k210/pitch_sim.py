"""glados-k210 pitchsim: ttsrun's CPU stages on QEMU against the host references: PhonemeNet (phon_ref) and the pitch
path (decoder_f0e, TuneGRU, the decoder input's F0 codes; pitch_ref), fed the host's F0Net output. Accuracy only (QEMU has no KPU and its timing means nothing).

    python -m tools.k210.pitch_sim prep EXPORT_DIR SIM_DIR     # EXPORT_DIR: tts_export.py --full output
    (build pitchsim with PITCHSIM_DIR=SIM_DIR, run it on QEMU with the console to SIM_DIR/dump.txt: see its main.rs)
    python -m tools.k210.pitch_sim check EXPORT_DIR SIM_DIR
"""
import argparse
import shutil
import struct
from pathlib import Path

import numpy as np

CH = 384   # decoder channels (DECQ out_scale length)


def decq(sd):
    b = (Path(sd) / 'DECQ.BIN').read_bytes()
    magic, w, halo, c_in, ch, _, _ = struct.unpack('<5IfI', b[:28])
    assert magic == 0x51434544 and ch == CH
    o = 28 + 4 * ch
    in_scale = np.frombuffer(b[o:o + 4 * c_in], '<f4')
    iq_s, iq_zp = struct.unpack('<fI', b[o + 4 * c_in:o + 4 * c_in + 8])
    return c_in, in_scale[c_in - 3:], iq_s, iq_zp


def line_tokens(path):
    """LIN4's phoneme tokens"""
    b = path.read_bytes()
    magic, L = struct.unpack('<I', b[:4])[0], struct.unpack('<I', b[36:40])[0]
    assert magic == 0x344E494C, 'LIN4 (tts_export.py --full)'
    return np.frombuffer(b[40:40 + 2 * L], '<u2')


def line_cluster(path):
    return struct.unpack('<I', path.read_bytes()[16:20])[0]


def lines(exp):
    ref = Path(exp) / 'ref'
    n = 0
    while (ref / f'F0RAW{n}.npy').exists():
        n += 1
    return n


def prep(exp, sim):
    exp, sim = Path(exp), Path(sim)
    sim.mkdir(parents=True, exist_ok=True)
    shutil.copy(exp / 'sd/TUNEG.BIN', sim / 'TUNEG.BIN')
    shutil.copy(exp / 'sd/PHONW.BIN', sim / 'PHONW.BIN')
    c_in, ins, iq_s, iq_zp = decq(exp / 'sd')
    n = lines(exp)
    blob = lambda x: struct.pack('<I', len(x)) + x + bytes(-len(x) % 4)
    b = struct.pack('<3I', 0x4D495350, n, c_in) + ins.astype('<f4').tobytes() + struct.pack('<fI', iq_s, iq_zp)
    b += blob((exp / 'sd/DECQ.BIN').read_bytes())
    for i in range(n):
        raw = np.load(exp / f'ref/F0RAW{i}.npy').astype('<f4')
        codes = np.load(exp / f'ref/PHONQ{i}.npy').astype(np.uint8)
        assert codes.shape[1] == raw.shape[1]
        cb = codes.tobytes(); cb += bytes(-len(cb) % 4)
        tok = line_tokens(exp / f'sd/LINE{i}.BIN'); assert (tok == np.load(exp / f'ref/TOK{i}.npy')).all(); tb = tok.tobytes(); tb += bytes(-len(tb) % 4)
        cl = line_cluster(exp / f'sd/LINE{i}.BIN')
        b += struct.pack('<4I', raw.shape[1], codes.shape[0], len(tok), cl) + tb + cb + raw.tobytes()
        b += blob((exp / f'sd/LINE{i}.BIN').read_bytes()) + blob((exp / f'sd/F0Q{cl}.BIN').read_bytes())
    (sim / 'PSIM.BIN').write_bytes(b)
    print(f'{sim}/PSIM.BIN: {n} lines, {len(b)} B; TUNEG.BIN, PHONW.BIN copied')


def parse_dump(path):
    out, cur = {}, None
    for l in Path(path).read_text(errors='replace').splitlines():
        p = l.split()
        if len(p) >= 2 and p[0] == 'maps':
            print(l)
        elif len(p) == 2 and p[0] in ('dec', 'tune', 'q', 'pf', 'pd'):
            cur = (p[0], int(p[1])); out[cur] = []
        elif l.strip() == 'end':
            cur = None
        elif cur and p:
            out[cur] += [int(x, 16) for x in p]
    return out


def check(exp, sim):
    from tools.k210.pitch_ref import decoder_f0e, read_tune
    exp, sim = Path(exp), Path(sim)
    d = parse_dump(sim / 'dump.txt')
    _, ins, iq_s, iq_zp = decq(exp / 'sd')
    tune = read_tune(exp / 'sd/TUNEG.BIN')
    cents = 1200 / np.log(2)
    for i in range(lines(exp)):
        if ('q', i) not in d:
            print(f'LINE{i}: missing from the dump'); continue
        hf, hd = np.load(exp / f'ref/PHF{i}.npy'), np.load(exp / f'ref/PHD{i}.npy'); L = len(hd)
        df = np.array(d[('pf', i)], np.uint32).view(np.float32).reshape(-1, L); dd = np.array(d[('pd', i)])
        print(f'LINE{i} PhonemeNet ({L} tokens): features vs phon_ref SNR {10 * np.log10((hf ** 2).sum() / ((df - hf) ** 2).sum()):.1f} dB, '
              f'max |err| {np.abs(df - hf).max():.2e}; durations differing {int((dd != hd).sum())} / {L}')
        raw = np.load(exp / f'ref/F0RAW{i}.npy'); T = raw.shape[1]
        f32 = lambda k: np.array(d[(k, i)], np.uint32).view(np.float32).reshape(3, T)
        dev_dec, dev_tune = f32('dec'), f32('tune')
        dev_q = np.array(d[('q', i)], np.int64).reshape(3, T)
        h_dec = decoder_f0e(raw)
        h_tune = np.load(exp / f'ref/F0E{i}.npy')
        h_q = np.clip(np.round(h_tune.astype(np.float64) * ins.astype(np.float64)[:, None] * np.float64(iq_s) + iq_zp), 0, 255).astype(np.int64)
        v = h_tune[1] > 0
        dc = (dev_tune[0] - h_tune[0])[v] * cents
        tc_h = (h_tune[0] - h_dec[0])[v] * cents          # the correction itself, for scale
        print(f'LINE{i} (T {T}, {v.sum()} voiced): decoder_f0e max |err| {np.abs(dev_dec - h_dec).max():.2e}; '
              f'TuneGRU log-F0 err max {np.abs(dc).max():.3f} c, mean {np.abs(dc).mean():.4f} c (correction rms {np.sqrt((tc_h ** 2).mean()):.1f} c); '
              f'F0 codes differing {int((dev_q != h_q).sum())} / {dev_q.size} (max {int(np.abs(dev_q - h_q).max())})')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('cmd', choices=['prep', 'check'])
    ap.add_argument('export_dir')
    ap.add_argument('sim_dir')
    a = ap.parse_args()
    (prep if a.cmd == 'prep' else check)(a.export_dir, a.sim_dir)


if __name__ == '__main__':
    main()
