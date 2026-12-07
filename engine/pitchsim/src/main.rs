//! ttsrun's pitch-path CPU stages (ttsrun/src/pitch.rs) on QEMU `virt`, for accuracy only (not timing; no KPU there):
//! PhonemeNet (tokens + preset -> features, durations), and the host's F0Net output per line -> decoder_f0e -> TuneGRU ->
//! the decoder input's F0 codes, dumped as hex on the
//! console for glados-tts `tools/k210/pitch_sim.py`, which writes the inputs and checks the dump against pitch_ref.
//!
//!     python -m tools.k210.pitch_sim prep EXPORT_DIR SIM_DIR      # EXPORT_DIR from tts_export.py --full
//!     PITCHSIM_DIR=SIM_DIR cargo build --release -p pitchsim (lp64f flags as in the README)
//!     qemu-system-riscv64 -machine virt -smp 2 -bios none -nographic -kernel .../pitchsim > SIM_DIR/dump.txt
//!     python -m tools.k210.pitch_sim check EXPORT_DIR SIM_DIR
//!
//! PSIM.BIN: 'PSIM', n lines, c_in, f32 in_scale [3] (the decoder's F0 channels), f32 iq scale, u32 iq zp, then per
//! line: T, P, L, preset cluster, u16 tokens [L] (padded to 4), u8 PhonemeNet codes [P, T] (padded to 4), f32 raw [3, T],
//! then its LINEn.BIN and F0Qc.BIN (u32 length + bytes, padded to 4); DECQ.BIN the same way after the header. The maps
//! built from the device's PhonemeNet output are compared here with the host's in LINEn.BIN (memory.x: 32M, QEMU only).
#![no_std]
#![no_main]

#[path = "../../ttsrun/src/pitch.rs"]
mod pitch;
#[path = "../../ttsrun/src/phon.rs"]
mod phon;
#[path = "../../ttsrun/src/maps.rs"]
mod maps;

use core::fmt::Write;
use k210 as _;
use k210_rt as _;

struct W;
impl Write for W {
    fn write_str(&mut self, s: &str) -> core::fmt::Result {
        for b in s.bytes() {
            unsafe {
                while core::ptr::read_volatile(0x1000_0005 as *const u8) & 0x20 == 0 {}
                core::ptr::write_volatile(0x1000_0000 as *mut u8, b);
            }
        }
        Ok(())
    }
}

fn exit(code: u32) -> ! {
    unsafe { core::ptr::write_volatile(0x10_0000 as *mut u32, if code == 0 { 0x5555 } else { (code << 16) | 0x3333 }) };
    loop {}
}

#[repr(C, align(64))]
struct Al<T: ?Sized>(T);
static TUNEG: &Al<[u8]> = &Al(*include_bytes!(concat!(env!("PITCHSIM_DIR"), "/TUNEG.BIN")));
static PHONW: &Al<[u8]> = &Al(*include_bytes!(concat!(env!("PITCHSIM_DIR"), "/PHONW.BIN")));
static PSIM: &Al<[u8]> = &Al(*include_bytes!(concat!(env!("PITCHSIM_DIR"), "/PSIM.BIN")));

const MAX_T: usize = 2100;
static mut F0E: [f32; 3 * MAX_T] = [0.0; 3 * MAX_T];
static mut MAP: [u8; 1 << 20] = [0; 1 << 20];
static mut PH: [u16; MAX_T] = [0; MAX_T];
static mut POS: [f32; maps::POS_CH * MAX_T] = [0.0; maps::POS_CH * MAX_T];

fn blob(b: &'static [u8], o: &mut usize) -> &'static [u8] {
    let n = u32_at(b, *o);
    let v = &b[*o + 4..*o + 4 + n];
    *o += 4 + (n + 3) / 4 * 4;
    v
}
fn f32s(b: &'static [u8], o: usize, n: usize) -> &'static [f32] {
    assert!((b.as_ptr() as usize + o) % 4 == 0);
    unsafe { core::slice::from_raw_parts(b.as_ptr().add(o) as *const f32, n) }
}
/// build a map into MAP and count the bytes differing from the host's image
fn map_check(host: &[u8], c: usize, h: usize, w: usize, halo: usize, t: usize, val: impl Fn(usize, usize) -> f32, ins: &[f32], iq_s: f32, iq_zp: u32) -> (usize, usize) {
    let m = unsafe { &mut *core::ptr::addr_of_mut!(MAP) };
    maps::fill(m.as_mut_ptr(), c, h, w, halo, t, val, ins, iq_s, iq_zp);
    let n = k210::kpu::map_lines(c, h, w) * 64;
    assert_eq!(n, host.len());
    (m[..n].iter().zip(host).filter(|(a, b)| a != b).count(), n)
}

fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}
fn f32_at(b: &[u8], o: usize) -> f32 {
    f32::from_le_bytes(b[o..o + 4].try_into().unwrap())
}

fn dump(tag: &str, i: usize, v: impl Iterator<Item = u32>) {
    let _ = write!(W, "{tag} {i}");
    for (k, x) in v.enumerate() {
        let _ = write!(W, "{}{x:x}", if k % 32 == 0 { "\n" } else { " " });
    }
    let _ = writeln!(W, "\nend");
}

#[no_mangle]
fn main() -> ! {
    let tune = pitch::TuneG::parse(&TUNEG.0);
    let ph = phon::Phon::parse(&PHONW.0);
    let mut dur = [0u32; phon::MAX_TOK];
    let b: &'static [u8] = &PSIM.0;
    assert_eq!(u32_at(b, 0), 0x4D495350, "PSIM magic");
    let (n, _c_in) = (u32_at(b, 4), u32_at(b, 8));
    let in_s = [f32_at(b, 12), f32_at(b, 16), f32_at(b, 20)];
    let (iq_s, iq_zp) = (f32_at(b, 24), u32_at(b, 28) as u32);
    let mut o = 32;
    let decq = blob(b, &mut o);
    let (wid, halo, dc_in, ch) = (u32_at(decq, 4), u32_at(decq, 8), u32_at(decq, 12), u32_at(decq, 16));
    let d_ins = f32s(decq, 28 + 4 * ch, dc_in);
    let (d_iqs, d_iqz) = (f32_at(decq, 28 + 4 * ch + 4 * dc_in), u32_at(decq, 32 + 4 * ch + 4 * dc_in) as u32);
    let _ = writeln!(W, "pitchsim: {n} lines");
    for i in 0..n {
        let (t, p, l, cl) = (u32_at(b, o), u32_at(b, o + 4), u32_at(b, o + 8), u32_at(b, o + 12));
        assert!(t <= MAX_T);
        o += 16;
        let tok = unsafe { core::slice::from_raw_parts(b.as_ptr().add(o) as *const u16, l) };
        o += (2 * l + 3) / 4 * 4;
        assert!(ph.has_preset(cl));
        let x = ph.run(tok, cl, &mut dur);
        dump("pf", i, (0..phon::DIM * l).map(|k| x[(k / l) * phon::LP + k % l + 1].to_bits()));
        dump("pd", i, dur[..l].iter().copied());
        let codes = &b[o..o + p * t];
        o += (p * t + 3) / 4 * 4;
        let raw = unsafe { core::slice::from_raw_parts(b.as_ptr().add(o) as *const f32, 3 * t) };
        o += 12 * t;
        // the maps from the device's PhonemeNet output vs the host's
        let (line, f0q) = (blob(b, &mut o), blob(b, &mut o));
        assert!(u32_at(line, 0) == 0x344E494C && u32_at(f0q, 0) == 0x3251_3046);
        let g = |k: usize| u32_at(line, 4 * k);
        let (hop, sr, h_f0, h, f0_bytes, map_bytes) = (g(2), g(3), g(5), g(6), g(7), g(8));
        let hb = 40 + (2 * l + 3) / 4 * 4;
        let (fw, fhalo, fc_in) = (u32_at(f0q, 4), u32_at(f0q, 8), u32_at(f0q, 12));
        let f_ins = f32s(f0q, 48, fc_in);
        let (f_iqs, f_iqz) = (f32_at(f0q, 48 + 4 * fc_in), u32_at(f0q, 52 + 4 * fc_in) as u32);
        let (ph_, pos) = unsafe { (&mut (&mut *core::ptr::addr_of_mut!(PH))[..], &mut (&mut *core::ptr::addr_of_mut!(POS))[..]) };
        let mut nf = [0u32; phon::MAX_TOK];
        let td = maps::frames(&dur[..l], sr, hop, &mut nf, ph_);
        let (hf, hd) = (maps::fold_rows(td, fw, fhalo), maps::fold_rows(td, wid, halo));
        if td == t && hf == h_f0 && hd == h {
            maps::pos_channels(tok, &nf[..l], ph_, td, pos);
            let feat = |c: usize, i: usize| x[c * phon::LP + ph_[i] as usize + 1];
            let (e0, n0) = map_check(&line[hb..hb + f0_bytes], fc_in, hf, fw, fhalo, td,
                                     |c, i| if c < phon::DIM { feat(c, i) } else { pos[(c - phon::DIM) * td + i] }, f_ins, f_iqs, f_iqz);
            let (e1, n1) = map_check(&line[hb + f0_bytes..hb + f0_bytes + map_bytes], dc_in, hd, wid, halo, td,
                                     |c, i| if c < phon::DIM { feat(c, i) } else { 0.0 }, d_ins, d_iqs, d_iqz);
            let _ = writeln!(W, "maps {i}: T {td}, F0Net map {e0} / {n0} bytes differ, decoder map {e1} / {n1} bytes differ");
        } else {
            let _ = writeln!(W, "maps {i}: MISMATCH T {td} vs {t}, rows {hf} vs {h_f0}, {hd} vs {h}");
        }
        let f0e = unsafe { &mut (&mut *core::ptr::addr_of_mut!(F0E))[..3 * t] };
        pitch::decoder_f0e(raw, t, 0.0, 0.0, f0e);
        dump("dec", i, f0e.iter().map(|v| v.to_bits()));
        tune.tune(|j, out| out.iter_mut().enumerate().for_each(|(c, v)| *v = codes[c * t + j]), f0e, t);
        dump("tune", i, f0e.iter().map(|v| v.to_bits()));
        dump("q", i, (0..3 * t).map(|k| pitch::quant_in(f0e[k], in_s[k / t], iq_s, iq_zp) as u32));
    }
    let _ = writeln!(W, "pitchsim done");
    exit(0)
}

#[no_mangle]
fn trap_handler(mcause: usize, mepc: usize, mtval: usize) -> ! {
    let _ = writeln!(W, "TRAP mcause {mcause:#x} mepc {mepc:#x} mtval {mtval:#x}");
    exit(2)
}

#[panic_handler]
fn panic(info: &core::panic::PanicInfo) -> ! {
    let _ = writeln!(W, "PANIC {info}");
    exit(1)
}
