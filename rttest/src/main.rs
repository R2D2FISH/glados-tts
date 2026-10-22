//! k210-rt checks (board, or QEMU with --features qemu):
//!     cargo build --release -p rttest --features qemu
//!     qemu-system-riscv64 -machine virt -bios none -nographic -kernel target/riscv64gc-unknown-none-elf/release/rttest
//! 1. FP registers across interrupts: singles in the even f registers and doubles (with +0.0 and -0.0)
//!    in the odd ones, half of each put there by fmv and half by flw/fld (the K210 keeps them differently), held through a busy loop while a fast timer interrupt scrambles all 32 of them.
//!    On the K210 this is the no-NaN-boxing case (sm64-k210 tools/k210fpu): singles saved with fsd only
//!    came back as garbage.
//! 2. Misaligned load/store emulation, decoded from a frame (every form the emulation handles; QEMU
//!    never traps on them, so this is its only coverage there).
//! 3. Live misaligned accesses: on the board they trap and are emulated (`misaligned_count` grows,
//!    `misaligned_last` is the last one's address); on QEMU they just run.
//! 4. Stack painting: the high-water mark grows by a deep frame; the guard below the stack is intact.
#![no_std]
#![no_main]

use core::ptr::addr_of;
use core::sync::atomic::{AtomicU32, Ordering};
use k210 as _;
use k210_rt::TrapFrame;

#[cfg(feature = "qemu")]
mod con {
    pub struct W;
    impl core::fmt::Write for W {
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
    pub fn init() {}
}

#[cfg(not(feature = "qemu"))]
mod con {
    pub struct W;
    impl core::fmt::Write for W {
        fn write_str(&mut self, s: &str) -> core::fmt::Result {
            core::fmt::Write::write_str(&mut k210::uarths::Writer, s)
        }
    }
    pub fn init() {
        dock::console(115_200);
    }
}

macro_rules! say {
    ($($t:tt)*) => {{
        use core::fmt::Write;
        let _ = writeln!(con::W, $($t)*);
    }};
}

static FAILS: AtomicU32 = AtomicU32::new(0);

fn check(ok: bool, what: core::fmt::Arguments) {
    if !ok {
        FAILS.fetch_add(1, Ordering::Relaxed);
    }
    say!("{:<4} {}", if ok { "ok" } else { "FAIL" }, what);
}

// ---------------------------------------------------------------- 1. FP across interrupts

const MTIMECMP0: usize = 0x0200_4000;
const MTIME: usize = 0x0200_BFF8;
const TICK: u64 = 200; // mtime ticks between interrupts: 25 us on the board, 20 us on QEMU
static IRQS: AtomicU32 = AtomicU32::new(0);

fn mtime() -> u64 {
    unsafe { core::ptr::read_volatile(MTIME as *const u64) }
}

fn on_timer() {
    unsafe { core::ptr::write_volatile(MTIMECMP0 as *mut u64, mtime() + TICK) };
    IRQS.fetch_add(1, Ordering::Relaxed);
    // a handler that uses every FP register (this also makes the compiler spill fs0-fs11 with fsd/fld)
    let g = 0x7ff8_dead_beef_0bad_u64 ^ IRQS.load(Ordering::Relaxed) as u64;
    unsafe {
        core::arch::asm!(
            "fmv.d.x f0, {g}",
            "fmv.d.x f1, {g}",
            "fmv.d.x f2, {g}",
            "fmv.d.x f3, {g}",
            "fmv.d.x f4, {g}",
            "fmv.d.x f5, {g}",
            "fmv.d.x f6, {g}",
            "fmv.d.x f7, {g}",
            "fmv.d.x f8, {g}",
            "fmv.d.x f9, {g}",
            "fmv.d.x f10, {g}",
            "fmv.d.x f11, {g}",
            "fmv.d.x f12, {g}",
            "fmv.d.x f13, {g}",
            "fmv.d.x f14, {g}",
            "fmv.d.x f15, {g}",
            "fmv.d.x f16, {g}",
            "fmv.d.x f17, {g}",
            "fmv.d.x f18, {g}",
            "fmv.d.x f19, {g}",
            "fmv.d.x f20, {g}",
            "fmv.d.x f21, {g}",
            "fmv.d.x f22, {g}",
            "fmv.d.x f23, {g}",
            "fmv.d.x f24, {g}",
            "fmv.d.x f25, {g}",
            "fmv.d.x f26, {g}",
            "fmv.d.x f27, {g}",
            "fmv.d.x f28, {g}",
            "fmv.d.x f29, {g}",
            "fmv.d.x f30, {g}",
            "fmv.d.x f31, {g}",
            g = in(reg) g, out("f0") _, out("f1") _, out("f2") _, out("f3") _, out("f4") _, out("f5") _, out("f6") _, out("f7") _, out("f8") _, out("f9") _, out("f10") _, out("f11") _, out("f12") _, out("f13") _, out("f14") _, out("f15") _, out("f16") _, out("f17") _, out("f18") _, out("f19") _, out("f20") _, out("f21") _, out("f22") _, out("f23") _, out("f24") _, out("f25") _, out("f26") _, out("f27") _, out("f28") _, out("f29") _, out("f30") _, out("f31") _,
        )
    };
}

fn fp_values() -> [u64; 32] {
    let mut v = [0u64; 32];
    // +0.0 reaches f4 by fmv.w.x and f6 by flw, f1 by fmv.d.x and f7 by fld
    let singles = [1.5f32, -2.25, 0.0, 0.0, -0.0, 1e-30, 6.02e23, -123.456, 0.1, 7.0, -1e10, 2.5e-3, 42.0, -0.5, 9.99, 1.0];
    let doubles = [0.0f64, -0.0, 2.718281828459045, 0.0, 1e-300, 0.1, -7.5, 3.0, 1234.5678, -0.25, 6.0, 1.0e20, -9.0, 0.3, 100.0, -1.5];
    for i in 0..16 {
        v[2 * i] = singles[i].to_bits() as u64;
        v[2 * i + 1] = doubles[i].to_bits();
    }
    v
}

fn fp_test() {
    k210_rt::set_timer_hook(on_timer);
    let vals = fp_values();
    let mut got = [0u64; 32];
    let n: u64 = 50_000_000;
    unsafe {
        core::ptr::write_volatile(MTIMECMP0 as *mut u64, mtime() + TICK);
        core::arch::asm!("csrs mie, {0}", "csrs mstatus, {1}", in(reg) 1usize << 7, in(reg) 1usize << 3);
        core::arch::asm!(
            "ld t0, 0({v})", "fmv.w.x f0, t0",
            "ld t0, 8({v})", "fmv.d.x f1, t0",
            "flw f2, 16({v})",
            "fld f3, 24({v})",
            "ld t0, 32({v})", "fmv.w.x f4, t0",
            "ld t0, 40({v})", "fmv.d.x f5, t0",
            "flw f6, 48({v})",
            "fld f7, 56({v})",
            "ld t0, 64({v})", "fmv.w.x f8, t0",
            "ld t0, 72({v})", "fmv.d.x f9, t0",
            "flw f10, 80({v})",
            "fld f11, 88({v})",
            "ld t0, 96({v})", "fmv.w.x f12, t0",
            "ld t0, 104({v})", "fmv.d.x f13, t0",
            "flw f14, 112({v})",
            "fld f15, 120({v})",
            "ld t0, 128({v})", "fmv.w.x f16, t0",
            "ld t0, 136({v})", "fmv.d.x f17, t0",
            "flw f18, 144({v})",
            "fld f19, 152({v})",
            "ld t0, 160({v})", "fmv.w.x f20, t0",
            "ld t0, 168({v})", "fmv.d.x f21, t0",
            "flw f22, 176({v})",
            "fld f23, 184({v})",
            "ld t0, 192({v})", "fmv.w.x f24, t0",
            "ld t0, 200({v})", "fmv.d.x f25, t0",
            "flw f26, 208({v})",
            "fld f27, 216({v})",
            "ld t0, 224({v})", "fmv.w.x f28, t0",
            "ld t0, 232({v})", "fmv.d.x f29, t0",
            "flw f30, 240({v})",
            "fld f31, 248({v})",
            "2: addi {n}, {n}, -1", "bnez {n}, 2b",
            "fmv.x.w t0, f0", "sd t0, 0({o})",
            "fmv.x.d t0, f1", "sd t0, 8({o})",
            "fmv.x.w t0, f2", "sd t0, 16({o})",
            "fmv.x.d t0, f3", "sd t0, 24({o})",
            "fmv.x.w t0, f4", "sd t0, 32({o})",
            "fmv.x.d t0, f5", "sd t0, 40({o})",
            "fmv.x.w t0, f6", "sd t0, 48({o})",
            "fmv.x.d t0, f7", "sd t0, 56({o})",
            "fmv.x.w t0, f8", "sd t0, 64({o})",
            "fmv.x.d t0, f9", "sd t0, 72({o})",
            "fmv.x.w t0, f10", "sd t0, 80({o})",
            "fmv.x.d t0, f11", "sd t0, 88({o})",
            "fmv.x.w t0, f12", "sd t0, 96({o})",
            "fmv.x.d t0, f13", "sd t0, 104({o})",
            "fmv.x.w t0, f14", "sd t0, 112({o})",
            "fmv.x.d t0, f15", "sd t0, 120({o})",
            "fmv.x.w t0, f16", "sd t0, 128({o})",
            "fmv.x.d t0, f17", "sd t0, 136({o})",
            "fmv.x.w t0, f18", "sd t0, 144({o})",
            "fmv.x.d t0, f19", "sd t0, 152({o})",
            "fmv.x.w t0, f20", "sd t0, 160({o})",
            "fmv.x.d t0, f21", "sd t0, 168({o})",
            "fmv.x.w t0, f22", "sd t0, 176({o})",
            "fmv.x.d t0, f23", "sd t0, 184({o})",
            "fmv.x.w t0, f24", "sd t0, 192({o})",
            "fmv.x.d t0, f25", "sd t0, 200({o})",
            "fmv.x.w t0, f26", "sd t0, 208({o})",
            "fmv.x.d t0, f27", "sd t0, 216({o})",
            "fmv.x.w t0, f28", "sd t0, 224({o})",
            "fmv.x.d t0, f29", "sd t0, 232({o})",
            "fmv.x.w t0, f30", "sd t0, 240({o})",
            "fmv.x.d t0, f31", "sd t0, 248({o})",
            v = in(reg) vals.as_ptr(), o = in(reg) got.as_mut_ptr(), n = inout(reg) n => _,
            out("t0") _, out("f0") _, out("f1") _, out("f2") _, out("f3") _, out("f4") _, out("f5") _, out("f6") _, out("f7") _, out("f8") _, out("f9") _, out("f10") _, out("f11") _, out("f12") _, out("f13") _, out("f14") _, out("f15") _, out("f16") _, out("f17") _, out("f18") _, out("f19") _, out("f20") _, out("f21") _, out("f22") _, out("f23") _, out("f24") _, out("f25") _, out("f26") _, out("f27") _, out("f28") _, out("f29") _, out("f30") _, out("f31") _,
        );
        core::arch::asm!("csrc mstatus, {0}", "csrc mie, {1}", in(reg) 1usize << 3, in(reg) 1usize << 7);
        core::ptr::write_volatile(MTIMECMP0 as *mut u64, u64::MAX);
    }
    let irqs = IRQS.load(Ordering::Relaxed);
    let mut bad = 0;
    for i in 0..32 {
        // a single reads back through fmv.x.w as 32 bits
        let want = if i % 2 == 0 { vals[i] as u32 as u64 } else { vals[i] };
        let have = if i % 2 == 0 { got[i] as u32 as u64 } else { got[i] };
        if want != have {
            bad += 1;
            say!("     f{i}: {} {want:#x}, got {have:#x}", if i % 2 == 0 { "single" } else { "double" });
        }
    }
    check(irqs > 100 && bad == 0, format_args!("FP registers across {irqs} interrupts: {bad} of 32 changed"));
}

// ---------------------------------------------------------------- 2. emulation from a frame

core::arch::global_asm!(
    r#"
    .section .rodata.rttest_insns, "a"
    .option push
    .option norvc
    .global RT_LD, RT_LDN, RT_LW, RT_LWU, RT_LH, RT_LHU, RT_SD, RT_SDN, RT_SW, RT_SH, RT_FLD, RT_FLW, RT_FSD, RT_FSW
RT_LD:  ld a0, 3(a1)
RT_LDN: ld s2, -5(a1)
RT_LW:  lw a0, 5(a1)
RT_LWU: lwu t3, 5(a1)
RT_LH:  lh a0, 7(a1)
RT_LHU: lhu a0, 7(a1)
RT_SD:  sd a2, 9(a1)
RT_SDN: sd s1, -7(a1)
RT_SW:  sw a2, 9(a1)
RT_SH:  sh a2, 9(a1)
RT_FLD: fld fa0, 3(a1)
RT_FLW: flw fs5, 5(a1)
RT_FSD: fsd fa2, 9(a1)
RT_FSW: fsw ft3, 9(a1)
    .option rvc
    .global RT_CLD, RT_CLW, RT_CSD, RT_CSW, RT_CFLD, RT_CFSD, RT_CLDSP, RT_CLWSP, RT_CSDSP, RT_CSWSP, RT_CFLDSP, RT_CFSDSP
RT_CLD:    c.ld a0, 8(a1)
RT_CLW:    c.lw a0, 4(a1)
RT_CSD:    c.sd a2, 8(a1)
RT_CSW:    c.sw a2, 4(a1)
RT_CFLD:   c.fld fa0, 8(a1)
RT_CFSD:   c.fsd fa2, 8(a1)
RT_CLDSP:  c.ldsp s1, 16(sp)
RT_CLWSP:  c.lwsp s1, 12(sp)
RT_CSDSP:  c.sdsp s1, 16(sp)
RT_CSWSP:  c.swsp s1, 12(sp)
RT_CFLDSP: c.fldsp fs1, 16(sp)
RT_CFSDSP: c.fsdsp fs1, 16(sp)
    .option pop
"#
);

extern "C" {
    static RT_LD: u16; static RT_LDN: u16; static RT_LW: u16; static RT_LWU: u16; static RT_LH: u16;
    static RT_LHU: u16; static RT_SD: u16; static RT_SDN: u16; static RT_SW: u16; static RT_SH: u16;
    static RT_FLD: u16; static RT_FLW: u16; static RT_FSD: u16; static RT_FSW: u16;
    static RT_CLD: u16; static RT_CLW: u16; static RT_CSD: u16; static RT_CSW: u16; static RT_CFLD: u16;
    static RT_CFSD: u16; static RT_CLDSP: u16; static RT_CLWSP: u16; static RT_CSDSP: u16;
    static RT_CSWSP: u16; static RT_CFLDSP: u16; static RT_CFSDSP: u16;
}

#[derive(Clone, Copy)]
enum Kind {
    Load { signed: bool },
    Store,
}

struct Case {
    name: &'static str,
    insn: *const u16,
    len: usize,
    base: usize,     // base register
    base_off: usize, // its value: buf + base_off
    at: usize,       // the access: buf + at
    reg: usize,
    fp: bool,
    bytes: usize,
    kind: Kind,
}

const A0: usize = 10;
const A1: usize = 11;
const A2: usize = 12;
const S1: usize = 9;
const S2: usize = 18;
const T3: usize = 28;
const SP: usize = 2;

fn cases() -> [Case; 26] {
    use Kind::*;
    let l = Load { signed: false };
    let ls = Load { signed: true };
    macro_rules! c {
        ($n:expr, $i:ident, $len:expr, $b:expr, $bo:expr, $at:expr, $r:expr, $fp:expr, $by:expr, $k:expr) => {
            Case { name: $n, insn: addr_of!($i), len: $len, base: $b, base_off: $bo, at: $at, reg: $r, fp: $fp, bytes: $by, kind: $k }
        };
    }
    [
        c!("ld", RT_LD, 4, A1, 0, 3, A0, false, 8, l),
        c!("ld -imm", RT_LDN, 4, A1, 16, 11, S2, false, 8, l),
        c!("lw", RT_LW, 4, A1, 0, 5, A0, false, 4, ls),
        c!("lwu", RT_LWU, 4, A1, 0, 5, T3, false, 4, l),
        c!("lh", RT_LH, 4, A1, 0, 7, A0, false, 2, ls),
        c!("lhu", RT_LHU, 4, A1, 0, 7, A0, false, 2, l),
        c!("sd", RT_SD, 4, A1, 0, 9, A2, false, 8, Store),
        c!("sd -imm", RT_SDN, 4, A1, 20, 13, S1, false, 8, Store),
        c!("sw", RT_SW, 4, A1, 0, 9, A2, false, 4, Store),
        c!("sh", RT_SH, 4, A1, 0, 9, A2, false, 2, Store),
        c!("fld", RT_FLD, 4, A1, 0, 3, A0, true, 8, l),
        c!("flw", RT_FLW, 4, A1, 0, 5, 21, true, 4, l),
        c!("fsd", RT_FSD, 4, A1, 0, 9, A2, true, 8, Store),
        c!("fsw", RT_FSW, 4, A1, 0, 9, 3, true, 4, Store),
        c!("c.ld", RT_CLD, 2, A1, 3, 11, A0, false, 8, l),
        c!("c.lw", RT_CLW, 2, A1, 3, 7, A0, false, 4, ls),
        c!("c.sd", RT_CSD, 2, A1, 3, 11, A2, false, 8, Store),
        c!("c.sw", RT_CSW, 2, A1, 3, 7, A2, false, 4, Store),
        c!("c.fld", RT_CFLD, 2, A1, 3, 11, A0, true, 8, l),
        c!("c.fsd", RT_CFSD, 2, A1, 3, 11, A2, true, 8, Store),
        c!("c.ldsp", RT_CLDSP, 2, SP, 5, 21, S1, false, 8, l),
        c!("c.lwsp", RT_CLWSP, 2, SP, 5, 17, S1, false, 4, ls),
        c!("c.sdsp", RT_CSDSP, 2, SP, 5, 21, S1, false, 8, Store),
        c!("c.swsp", RT_CSWSP, 2, SP, 5, 17, S1, false, 4, Store),
        c!("c.fldsp", RT_CFLDSP, 2, SP, 5, 21, S1, true, 8, l),
        c!("c.fsdsp", RT_CFSDSP, 2, SP, 5, 21, S1, true, 8, Store),
    ]
}

fn pattern(buf: &mut [u8; 48]) {
    for (k, b) in buf.iter_mut().enumerate() {
        *b = 0x80 | (k as u8).wrapping_mul(37);
    }
}

fn le(b: &[u8]) -> u64 {
    b.iter().rev().fold(0, |v, &x| v << 8 | x as u64)
}

fn emulate_test() {
    let mut buf = [0u8; 48];
    let mut bad = 0;
    for c in cases() {
        pattern(&mut buf);
        let orig = buf;
        let mut f = TrapFrame { x: [0; 32], fd: [0; 32], fcsr: 0, fs: [0; 32] };
        f.x[c.base] = buf.as_ptr() as u64 + c.base_off as u64;
        let src = (0x1122_3344_5566_7788u64, 0xa1b2_c3d4_e5f6_0718u64, 0x9abc_def1u32);
        if c.fp { (f.fd[c.reg], f.fs[c.reg]) = (src.1, src.2) } else { f.x[c.reg] = src.0 }
        let next = k210_rt::emulate_misaligned(&mut f, c.insn as usize);
        let mut ok = next == Some(c.insn as usize + c.len);
        let span = c.at..c.at + c.bytes;
        match c.kind {
            Kind::Load { signed } => {
                let mut v = le(&orig[span]);
                if signed {
                    let sh = 64 - 8 * c.bytes as u32;
                    v = ((v << sh) as i64 >> sh) as u64;
                }
                ok &= buf == orig;
                ok &= match (c.fp, c.bytes) {
                    (false, _) => f.x[c.reg] == v,
                    (true, 8) if cfg!(feature = "qemu") => f.fd[c.reg] == v,
                    (true, 8) => f.fd[c.reg] == v && f.fs[c.reg] == 0,
                    (true, _) if cfg!(feature = "qemu") => f.fd[c.reg] == v | 0xffff_ffff_0000_0000,
                    (true, _) => f.fd[c.reg] == 0 && f.fs[c.reg] == v as u32,
                };
            }
            Kind::Store => {
                let v = match (c.fp, c.bytes) {
                    (false, _) => src.0,
                    (true, 8) => src.1,
                    (true, _) => src.2 as u64,
                };
                let mut want = orig;
                for k in 0..c.bytes {
                    want[c.at + k] = (v >> (8 * k)) as u8;
                }
                ok &= buf == want;
            }
        }
        if !ok {
            bad += 1;
            say!("     {}: next {:?} (insn {:#x}) x {:#x} fd {:#x} fs {:#x}", c.name, next, c.insn as usize,
                 f.x[c.reg], f.fd[c.reg], f.fs[c.reg]);
        }
    }
    check(bad == 0, format_args!("misaligned emulation from a frame: {} forms, {bad} wrong", cases().len()));
}

// ---------------------------------------------------------------- 3. live misaligned accesses

fn live_test() {
    #[repr(align(8))]
    struct Buf([u8; 48]);
    let mut b = Buf([0; 48]);
    pattern(&mut b.0);
    let p = b.0.as_mut_ptr();
    let n0 = k210_rt::misaligned_count();
    let (ld, lw, d, s): (u64, u64, u64, u32);
    unsafe {
        // the c.ld form: a0/a1 with an offset that is a multiple of 8 compress
        core::arch::asm!("ld a0, 8(a1)", in("a1") p.add(3), out("a0") ld);
        core::arch::asm!("lw {o}, 5({b})", b = in(reg) p, o = out(reg) lw);
        core::arch::asm!("sd {v}, 17({b})", b = in(reg) p, v = in(reg) 0x0102_0304_0506_0708u64);
        core::arch::asm!("fld {f}, 17({b})", "fsd {f}, 33({b})", "fmv.x.d {o}, {f}", b = in(reg) p, f = out(freg) _, o = out(reg) d);
        core::arch::asm!("flw {f}, 26({b})", "fadd.s {f}, {f}, {f}", "fmv.x.w {o}, {f}", b = in(reg) p, f = out(freg) _, o = out(reg) s);
    }
    let n = k210_rt::misaligned_count() - n0;
    let last = k210_rt::misaligned_last().map(|(_, a)| a);
    let mut want = Buf([0; 48]);
    pattern(&mut want.0);
    let w = &mut want.0;
    let want_ld = le(&w[11..19]);
    let want_lw = le(&w[5..9]) as u32 as i32 as i64 as u64;
    w[17..25].copy_from_slice(&0x0102_0304_0506_0708u64.to_le_bytes());
    w.copy_within(17..25, 33);
    let want_s = (f32::from_bits(le(&w[26..30]) as u32) * 2.0).to_bits();
    let ok = ld == want_ld && lw == want_lw && d == 0x0102_0304_0506_0708 && s == want_s && b.0 == *w;
    let expect_n = if cfg!(feature = "qemu") { 0 } else { 6 };
    // the flw at p + 26 was the last one emulated (QEMU: nothing live, the frame tests' entry stays)
    let where_ok = cfg!(feature = "qemu") || last == Some(p as usize + 26);
    check(ok && n == expect_n && where_ok && k210_rt::misaligned_first().is_some(),
          format_args!("live misaligned ld/lw/sd/fld/fsd/flw: values {}, {n} emulated (expect {expect_n}), last at {:#x} (buffer {p:?})",
                       if ok { "right" } else { "WRONG" }, last.unwrap_or(0)));
}

// ---------------------------------------------------------------- 4. stack painting

#[inline(never)]
fn deep(n: usize) -> u64 {
    let mut a = [0u64; 1024]; // 8 KiB of frame, all written
    for (i, w) in a.iter_mut().enumerate() {
        unsafe { core::ptr::write_volatile(w, (i * n) as u64) };
    }
    a.iter().map(|w| unsafe { core::ptr::read_volatile(w) }).sum()
}

fn stack_test() {
    let (lo, hi) = k210_rt::stack_bounds(0);
    let before = k210_rt::stack_used(0);
    core::hint::black_box(deep(core::hint::black_box(3)));
    let after = k210_rt::stack_used(0);
    let ok = before > 0 && after > before && after >= 8192 && after < hi - lo && k210_rt::stack_guard_intact(0);
    check(ok, format_args!("hart 0 stack {} KiB: {before} bytes used, {after} after an 8 KiB frame; guard intact {}",
                           (hi - lo) / 1024, k210_rt::stack_guard_intact(0)));
}

#[no_mangle]
fn main() -> ! {
    con::init();
    say!("\nrttest");
    fp_test();
    emulate_test();
    live_test();
    stack_test();
    let f = FAILS.load(Ordering::Relaxed);
    say!("rttest done: {}", if f == 0 { "all ok" } else { "FAILED" });
    loop {
        unsafe { core::arch::asm!("wfi") };
    }
}

#[no_mangle]
fn trap_handler(mcause: usize, mepc: usize, mtval: usize) -> ! {
    say!("TRAP mcause {mcause:#x} mepc {mepc:#x} mtval {mtval:#x}");
    loop {
        unsafe { core::arch::asm!("wfi") };
    }
}

#[panic_handler]
fn panic(info: &core::panic::PanicInfo) -> ! {
    say!("PANIC {info}");
    loop {
        unsafe { core::arch::asm!("wfi") };
    }
}
