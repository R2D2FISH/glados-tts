//! Startup for the K210 when the image runs straight from SRAM (no copy: .data is already in place).
//!
//! Hart 0: gp, sp, FPU on, .bss zeroed (uncached, see below), its stack painted, trap vector set,
//! then `main()`.
//! Hart 1: gp, its own stack (`.stack1`, painted), FPU on, trap vector, MSIE; then it sleeps in `wfi` until hart 0
//! publishes an entry point with `start_hart1` and sends it a software interrupt. Booted from flash
//! both harts enter `_start`; loaded over ISP, hart 1 waits in the boot ROM and the same IPI is what
//! should release it to the image start (to be confirmed on the board).
//! Software (IPI) and timer interrupts go to hooks set with `set_ipi_hook` / `set_timer_hook` (the
//! hook runs on the hart that took the interrupt; the IPI is already acknowledged).
//! Each stack has a painted guard gap below it; `stack_used(hart)` is the high-water mark and
//! `stack_guard_intact(hart)` tells whether the stack ever overflowed into its guard.
//! Feature `qemu`: QEMU `virt` (no 0x4000_0000 uncached alias; caches are not modelled).
//! The binary defines `#[no_mangle] fn main() -> !` and `#[no_mangle] fn trap_handler(mcause, mepc, mtval) -> !`
//! (exceptions). Machine external interrupts go to `k210_external_irq()` (provided by the k210 crate,
//! which claims the PLIC source and runs the registered handler); the trap entry saves every integer
//! and FP register (FP ones in both widths: the K210 FPU does not NaN-box, see `_trap`), so handlers
//! may use floats and interrupted code keeps its singles.
//! Misaligned loads and stores (integer and FP, compressed or not) trap on the K210 and are emulated
//! here, byte by byte (`misaligned_count()` counts them, `misaligned_first()` / `misaligned_last()`
//! say where); misaligned AMOs and anything else go to `trap_handler`. Feature `misaligned-fatal`:
//! no emulation, every misaligned access goes to `trap_handler` (debug builds: find them at once).
#![no_std]

core::arch::global_asm!(
    r#"
    .section .text.start, "ax"
    .global _start
_start:
    csrw mie, zero
    csrr t0, mhartid
    bnez t0, 9f
    .option push
    .option norelax
    la gp, __global_pointer$
    .option pop
    la sp, _stack_top
    li t0, 0x2000           /* mstatus.FS = initial: FPU on */
    csrs mstatus, t0
    fscsr zero
    /* zero .bss through the uncached alias (addr - 0x4000_0000): zeroing it through the cache would
       leave dirty lines that a later eviction writes over DMA/KPU buffers the CPU filled uncached */
    la t0, _sbss
    la t1, _ebss
    li t2, {alias}
    sub t0, t0, t2
    sub t1, t1, t2
1:  bgeu t0, t1, 2f
    sd zero, 0(t0)
    addi t0, t0, 8
    j 1b
2:  la t0, _stack_guard0    /* paint this hart's guard and stack (stack_used, stack_guard_intact) */
    la t1, _stack_top
    call k210_rt_paint
    la t0, _trap
    csrw mtvec, t0
    call main
8:  wfi
    j 8b
9:  .option push
    .option norelax
    la gp, __global_pointer$
    .option pop
    la sp, _stack1_top
    la t0, _stack_guard1
    la t1, _stack1_top
    call k210_rt_paint
    li t0, 0x2000
    csrs mstatus, t0
    fscsr zero
    la t0, _trap
    csrw mtvec, t0
    li t0, 8                /* MSIE: an IPI ends the wfi (mstatus.MIE stays off) */
    csrs mie, t0
    call k210_rt_hart1
    j 8b

    /* fill [t0, t1) with the stack paint; uses t0-t2 only (no stack) */
k210_rt_paint:
    li t2, {paint}
1:  bgeu t0, t1, 2f
    sd t2, 0(t0)
    addi t0, t0, 8
    j 1b
2:  ret

    /* Trap frame (`TrapFrame`): x[i] at 8*i (x[2] = the interrupted sp), the FP registers' fsd images
       at 256 + 8*i, fcsr at 512, their fsw images at 520 + 4*i. Every register is saved, not just the
       caller-saved ones: the misaligned-access emulation writes any rd, and on the K210 a handler built
       for lp64d would spill fs0-fs11 with fsd/fld, which loses singles:
       the K210 FPU does not NaN-box (sm64-k210 tools/k210fpu). Measured on the board (rttest's
       probe, 2026-10-19): fsd of a single put there by fmv.w.x stores 0, the same as a double +0.0;
       their fsw images differ (the single's, unless it is +0, is nonzero; the double's is 0). A single
       put there by flw stores a nonzero fsd image (fffffffe_xxxxxxxx) that fld restores. So each
       register is saved both ways and restored with flw when the fsd image is 0 and the fsw image is
       not, otherwise with fld (fld of 0 also reads back as a single +0).
       QEMU NaN-boxes (an fsd image of a single is never 0): fld. */
    .macro FSAVE i
    fsd f\i, 256+8*\i(sp)
    fsw f\i, 520+4*\i(sp)
    .endm
    .macro FREST i
    .if {nanbox}
    fld f\i, 256+8*\i(sp)
    .else
    ld t0, 256+8*\i(sp)
    bnez t0, 1f
    lwu t0, 520+4*\i(sp)
    beqz t0, 1f
    flw f\i, 520+4*\i(sp)
    j 2f
1:  fld f\i, 256+8*\i(sp)
2:
    .endif
    .endm

    .section .text.trap, "ax"
    .align 4
_trap:
    addi sp, sp, -{frame}
    sd x1, 8(sp)
    sd x3, 24(sp)
    sd x4, 32(sp)
    sd x5, 40(sp)
    sd x6, 48(sp)
    sd x7, 56(sp)
    sd x8, 64(sp)
    sd x9, 72(sp)
    sd x10, 80(sp)
    sd x11, 88(sp)
    sd x12, 96(sp)
    sd x13, 104(sp)
    sd x14, 112(sp)
    sd x15, 120(sp)
    sd x16, 128(sp)
    sd x17, 136(sp)
    sd x18, 144(sp)
    sd x19, 152(sp)
    sd x20, 160(sp)
    sd x21, 168(sp)
    sd x22, 176(sp)
    sd x23, 184(sp)
    sd x24, 192(sp)
    sd x25, 200(sp)
    sd x26, 208(sp)
    sd x27, 216(sp)
    sd x28, 224(sp)
    sd x29, 232(sp)
    sd x30, 240(sp)
    sd x31, 248(sp)
    addi t0, sp, {frame}
    sd t0, 16(sp)
    .irp i, 0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
    FSAVE \i
    .endr
    frcsr t0
    sd t0, 512(sp)
    csrr a0, mcause
    csrr a1, mepc
    csrr a2, mtval
    mv a3, sp
    call k210_rt_trap
    csrw mepc, a0
    ld t0, 512(sp)
    fscsr t0
    .irp i, 0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
    FREST \i
    .endr
    ld x1, 8(sp)
    ld x3, 24(sp)
    ld x4, 32(sp)
    ld x5, 40(sp)
    ld x6, 48(sp)
    ld x7, 56(sp)
    ld x8, 64(sp)
    ld x9, 72(sp)
    ld x10, 80(sp)
    ld x11, 88(sp)
    ld x12, 96(sp)
    ld x13, 104(sp)
    ld x14, 112(sp)
    ld x15, 120(sp)
    ld x16, 128(sp)
    ld x17, 136(sp)
    ld x18, 144(sp)
    ld x19, 152(sp)
    ld x20, 160(sp)
    ld x21, 168(sp)
    ld x22, 176(sp)
    ld x23, 184(sp)
    ld x24, 192(sp)
    ld x25, 200(sp)
    ld x26, 208(sp)
    ld x27, 216(sp)
    ld x28, 224(sp)
    ld x29, 232(sp)
    ld x30, 240(sp)
    ld x31, 248(sp)
    addi sp, sp, {frame}
    mret
"#,
    alias = const ALIAS,
    paint = const STACK_PAINT,
    nanbox = const cfg!(feature = "qemu") as u8,
    frame = const core::mem::size_of::<TrapFrame>(),
);

/// What every word of both stacks and their guards holds at boot.
pub const STACK_PAINT: u64 = 0x5afe_57ac_5afe_57ac;

extern "C" {
    static _stack_guard0: u64;
    static _stack_bottom: u64;
    static _stack_top: u64;
    static _stack_guard1: u64;
    static _stack1_bottom: u64;
    static _stack1_top: u64;
}

/// `hart`'s stack as [bottom, top). (Section symbols, unlike the absolute `_stack_size`, can be
/// addressed from Rust.)
pub fn stack_bounds(hart: usize) -> (usize, usize) {
    use core::ptr::addr_of;
    if hart == 0 {
        (addr_of!(_stack_bottom) as usize, addr_of!(_stack_top) as usize)
    } else {
        (addr_of!(_stack1_bottom) as usize, addr_of!(_stack1_top) as usize)
    }
}

fn guard(hart: usize) -> (usize, usize) {
    use core::ptr::addr_of;
    if hart == 0 {
        (addr_of!(_stack_guard0) as usize, addr_of!(_stack_bottom) as usize)
    } else {
        (addr_of!(_stack_guard1) as usize, addr_of!(_stack1_bottom) as usize)
    }
}

/// `hart`'s stack high-water mark: bytes from the top down to the deepest word ever written (the
/// paint is checked from the bottom up; a frame that skipped words without writing them is not seen).
pub fn stack_used(hart: usize) -> usize {
    let (lo, hi) = stack_bounds(hart);
    let mut p = lo;
    while p < hi && unsafe { core::ptr::read_volatile(p as *const u64) } == STACK_PAINT {
        p += 8;
    }
    hi - p
}

/// False once anything wrote into the guard below `hart`'s stack (`_stack_guard_size`, default 4 KiB):
/// that stack overflowed (hart 1's guard sits between the two stacks, hart 0's above .bss).
pub fn stack_guard_intact(hart: usize) -> bool {
    let (lo, hi) = guard(hart);
    (lo..hi).step_by(8).all(|p| unsafe { core::ptr::read_volatile(p as *const u64) } == STACK_PAINT)
}

/// Offset from a cached SRAM address to its uncached alias (0 under QEMU, which has no alias).
#[cfg(not(feature = "qemu"))]
pub const ALIAS: usize = 0x4000_0000;
#[cfg(feature = "qemu")]
pub const ALIAS: usize = 0;

/// The uncached view of a cached SRAM address (identity outside 0x8000_0000..0x8080_0000).
pub fn uncached<T>(p: *mut T) -> *mut T {
    let a = p as usize;
    if (0x8000_0000..0x8080_0000).contains(&a) { (a - ALIAS) as *mut T } else { p }
}

const CLINT: usize = 0x0200_0000;

/// This hart's id (0 or 1).
#[inline(always)]
pub fn hart_id() -> usize {
    let h: usize;
    unsafe { core::arch::asm!("csrr {0}, mhartid", out(reg) h) };
    h
}

/// Raise a software interrupt on `hart` (CLINT msip).
pub fn ipi(hart: usize) {
    unsafe { core::ptr::write_volatile((CLINT + 4 * hart) as *mut u32, 1) };
}

fn ipi_ack() {
    unsafe { core::ptr::write_volatile((CLINT + 4 * hart_id()) as *mut u32, 0) };
}

// Hart 1's start vector: in .data (part of the loaded image), so it reads 0 before hart 0 has even
// zeroed .bss, and through the uncached alias, so hart 1 never polls a stale line of its own cache.
#[link_section = ".data.hart1"]
static mut HART1_ENTRY: [usize; 2] = [0, 0];
const HART1_MAGIC: usize = 0x6c61_446f_5321_6831;

/// Start `entry` on hart 1 (call once, from hart 0). It runs with interrupts globally off (as `main`
/// does); its stack is `.stack1` (`_stack1_size`, default 64 KiB), above a guard gap
/// (`_stack_guard_size`) that separates it from hart 0's stack.
pub fn start_hart1(entry: fn() -> !) {
    let v = uncached(core::ptr::addr_of_mut!(HART1_ENTRY) as *mut usize);
    unsafe {
        core::ptr::write_volatile(v, entry as usize);
        core::ptr::write_volatile(v.add(1), entry as usize ^ HART1_MAGIC);
    }
    core::sync::atomic::fence(core::sync::atomic::Ordering::SeqCst);
    ipi(1);
}

#[no_mangle]
extern "C" fn k210_rt_hart1() -> ! {
    let v = uncached(core::ptr::addr_of_mut!(HART1_ENTRY) as *mut usize);
    loop {
        let (e, chk) = unsafe { (core::ptr::read_volatile(v), core::ptr::read_volatile(v.add(1))) };
        if e != 0 && e ^ HART1_MAGIC == chk {
            ipi_ack();
            let f: fn() -> ! = unsafe { core::mem::transmute(e) };
            f();
        }
        unsafe { core::arch::asm!("wfi") };
        ipi_ack();
    }
}

static IPI_HOOK: core::sync::atomic::AtomicUsize = core::sync::atomic::AtomicUsize::new(0);
static TIMER_HOOK: core::sync::atomic::AtomicUsize = core::sync::atomic::AtomicUsize::new(0);

/// Handler for machine software interrupts (IPIs), shared by both harts.
pub fn set_ipi_hook(f: fn()) {
    IPI_HOOK.store(f as usize, core::sync::atomic::Ordering::SeqCst);
}

/// Handler for machine timer interrupts, shared by both harts; it must move or disable this hart's
/// mtimecmp, or the interrupt fires again at once.
pub fn set_timer_hook(f: fn()) {
    TIMER_HOOK.store(f as usize, core::sync::atomic::Ordering::SeqCst);
}

fn call_hook(h: &core::sync::atomic::AtomicUsize) -> bool {
    let f = h.load(core::sync::atomic::Ordering::Acquire);
    if f != 0 {
        let f: fn() = unsafe { core::mem::transmute(f) };
        f();
    }
    f != 0
}

extern "C" {
    static _heap_start: u8;
}

/// First free byte after the stack (the rest of SRAM is the program's to use).
pub fn heap_start() -> usize {
    unsafe { &_heap_start as *const u8 as usize }
}

extern "Rust" {
    fn trap_handler(mcause: usize, mepc: usize, mtval: usize) -> !;
    fn k210_external_irq();
}

/// Every register of the interrupted code, as the trap entry saved it (see the comment there).
#[repr(C, align(16))]
pub struct TrapFrame {
    /// x0..x31 by number (x[0] is not saved; x[2] is the interrupted sp, not restored from here).
    pub x: [u64; 32],
    /// f0..f31 as `fsd` stored them.
    pub fd: [u64; 32],
    pub fcsr: u64,
    /// f0..f31 as `fsw` stored them.
    pub fs: [u32; 32],
}

impl TrapFrame {
    fn reg(&self, r: usize) -> u64 {
        if r == 0 { 0 } else { self.x[r] }
    }

    fn set_reg(&mut self, r: usize, v: u64) {
        if r != 0 {
            self.x[r] = v;
        }
    }

    /// Make the restore load `v` into f[r] as a double (`single` false) or a single.
    fn set_freg(&mut self, r: usize, v: u64, single: bool) {
        if cfg!(feature = "qemu") {
            self.fd[r] = if single { v | 0xffff_ffff_0000_0000 } else { v };
        } else if single {
            // fsd image 0 + nonzero fsw image: restored with flw (a single +0 goes through fld of 0)
            (self.fd[r], self.fs[r]) = (0, v as u32);
        } else {
            (self.fd[r], self.fs[r]) = (v, 0);
        }
    }
}

static MISALIGNED: core::sync::atomic::AtomicU32 = core::sync::atomic::AtomicU32::new(0);
// (pc, address) of the first and the latest emulated access, packed as pc << 32 | address (K210
// addresses fit in 32 bits) so a reader never pairs one hart's pc with the other's address; 0: none
static MISALIGNED_FIRST: core::sync::atomic::AtomicU64 = core::sync::atomic::AtomicU64::new(0);
static MISALIGNED_LAST: core::sync::atomic::AtomicU64 = core::sync::atomic::AtomicU64::new(0);

/// Misaligned loads and stores emulated so far (both harts). The K210 traps on them where QEMU does
/// not; each one costs a trap (~600 cycles), so a count that grows in a hot loop is worth fixing:
/// `misaligned_first` / `misaligned_last` say where. Feature `misaligned-fatal` turns the emulation
/// off: they go to `trap_handler` (mcause 4 or 6, mtval the address) like any other exception.
pub fn misaligned_count() -> u32 {
    MISALIGNED.load(core::sync::atomic::Ordering::Relaxed)
}

fn unpack(v: u64) -> Option<(usize, usize)> {
    (v != 0).then_some(((v >> 32) as usize, v as u32 as usize))
}

/// (pc, address) of the first misaligned access emulated since boot (either hart).
pub fn misaligned_first() -> Option<(usize, usize)> {
    unpack(MISALIGNED_FIRST.load(core::sync::atomic::Ordering::Relaxed))
}

/// (pc, address) of the latest misaligned access emulated (either hart).
pub fn misaligned_last() -> Option<(usize, usize)> {
    unpack(MISALIGNED_LAST.load(core::sync::atomic::Ordering::Relaxed))
}

/// One decoded load or store: (is_store, bytes, signed, fp, data register, address, instruction length).
struct Access {
    store: bool,
    bytes: usize,
    signed: bool,
    fp: bool,
    reg: usize,
    addr: u64,
    len: usize,
}

fn decode(f: &TrapFrame, pc: usize) -> Option<Access> {
    let lo = unsafe { core::ptr::read_volatile(pc as *const u16) } as u32;
    let bits = |v: u32, hi: u32, lo: u32| (v >> lo) & ((1 << (hi - lo + 1)) - 1);
    if lo & 3 == 3 {
        let i = lo | (unsafe { core::ptr::read_volatile((pc + 2) as *const u16) } as u32) << 16;
        let (op, f3, rd, rs1, rs2) = (i & 0x7f, bits(i, 14, 12), bits(i, 11, 7) as usize, bits(i, 19, 15) as usize, bits(i, 24, 20) as usize);
        let base = f.reg(rs1);
        let imm_i = (i as i32 >> 20) as i64 as u64;
        let imm_s = (((i as i32 >> 25) << 5) as u32 | bits(i, 11, 7)) as i32 as i64 as u64;
        let a = |store, bytes, signed, fp, reg, imm: u64| Some(Access { store, bytes, signed, fp, reg, addr: base.wrapping_add(imm), len: 4 });
        match (op, f3) {
            (0x03, 1) => a(false, 2, true, false, rd, imm_i),
            (0x03, 2) => a(false, 4, true, false, rd, imm_i),
            (0x03, 3) => a(false, 8, false, false, rd, imm_i),
            (0x03, 5) => a(false, 2, false, false, rd, imm_i),
            (0x03, 6) => a(false, 4, false, false, rd, imm_i),
            (0x07, 2) => a(false, 4, false, true, rd, imm_i),
            (0x07, 3) => a(false, 8, false, true, rd, imm_i),
            (0x23, 1) => a(true, 2, false, false, rs2, imm_s),
            (0x23, 2) => a(true, 4, false, false, rs2, imm_s),
            (0x23, 3) => a(true, 8, false, false, rs2, imm_s),
            (0x27, 2) => a(true, 4, false, true, rs2, imm_s),
            (0x27, 3) => a(true, 8, false, true, rs2, imm_s),
            _ => None,
        }
    } else {
        let (q, f3) = (lo & 3, bits(lo, 15, 13));
        let a = |store, bytes, signed, fp, reg: u32, base: u64, imm: u32| {
            Some(Access { store, bytes, signed, fp, reg: reg as usize, addr: base.wrapping_add(imm as u64), len: 2 })
        };
        // quadrant 0: rd'/rs2' at 4:2, rs1' at 9:7
        let (rp, rs1p) = (8 + bits(lo, 4, 2), f.reg(8 + bits(lo, 9, 7) as usize));
        let uimm_w = bits(lo, 12, 10) << 3 | bits(lo, 6, 6) << 2 | bits(lo, 5, 5) << 6;
        let uimm_d = bits(lo, 12, 10) << 3 | bits(lo, 6, 5) << 6;
        // quadrant 2: sp-relative
        let sp = f.reg(2);
        let (rd, rs2) = (bits(lo, 11, 7), bits(lo, 6, 2));
        let lwsp = bits(lo, 12, 12) << 5 | bits(lo, 6, 4) << 2 | bits(lo, 3, 2) << 6;
        let ldsp = bits(lo, 12, 12) << 5 | bits(lo, 6, 5) << 3 | bits(lo, 4, 2) << 6;
        let swsp = bits(lo, 12, 9) << 2 | bits(lo, 8, 7) << 6;
        let sdsp = bits(lo, 12, 10) << 3 | bits(lo, 9, 7) << 6;
        match (q, f3) {
            (0, 1) => a(false, 8, false, true, rp, rs1p, uimm_d),
            (0, 2) => a(false, 4, true, false, rp, rs1p, uimm_w),
            (0, 3) => a(false, 8, false, false, rp, rs1p, uimm_d),
            (0, 5) => a(true, 8, false, true, rp, rs1p, uimm_d),
            (0, 6) => a(true, 4, false, false, rp, rs1p, uimm_w),
            (0, 7) => a(true, 8, false, false, rp, rs1p, uimm_d),
            (2, 1) => a(false, 8, false, true, rd, sp, ldsp),
            (2, 2) if rd != 0 => a(false, 4, true, false, rd, sp, lwsp),
            (2, 3) if rd != 0 => a(false, 8, false, false, rd, sp, ldsp),
            (2, 5) => a(true, 8, false, true, rs2, sp, sdsp),
            (2, 6) => a(true, 4, false, false, rs2, sp, swsp),
            (2, 7) => a(true, 8, false, false, rs2, sp, sdsp),
            _ => None,
        }
    }
}

/// Emulate the misaligned load or store at `pc` byte by byte, returning the pc after it; None if it
/// is not one we handle (an AMO or LR/SC, or a load into sp). Public for tests only.
#[doc(hidden)]
pub fn emulate_misaligned(f: &mut TrapFrame, pc: usize) -> Option<usize> {
    let a = decode(f, pc)?;
    if a.store {
        let v = match (a.fp, a.bytes) {
            (true, 4) => f.fs[a.reg] as u64,
            (true, _) => f.fd[a.reg],
            _ => f.reg(a.reg),
        };
        for k in 0..a.bytes {
            unsafe { core::ptr::write_volatile((a.addr as usize + k) as *mut u8, (v >> (8 * k)) as u8) };
        }
    } else {
        if !a.fp && a.reg == 2 {
            return None;
        }
        let mut v = 0u64;
        for k in 0..a.bytes {
            v |= (unsafe { core::ptr::read_volatile((a.addr as usize + k) as *const u8) } as u64) << (8 * k);
        }
        if a.fp {
            f.set_freg(a.reg, v, a.bytes == 4);
        } else {
            let sh = 64 - 8 * a.bytes as u32;
            f.set_reg(a.reg, if a.signed { ((v << sh) as i64 >> sh) as u64 } else { v });
        }
    }
    use core::sync::atomic::Ordering::Relaxed;
    MISALIGNED.fetch_add(1, Relaxed);
    let at = (pc as u64) << 32 | a.addr as u32 as u64;
    let _ = MISALIGNED_FIRST.compare_exchange(0, at, Relaxed, Relaxed);
    MISALIGNED_LAST.store(at, Relaxed);
    Some(pc + a.len)
}

#[no_mangle]
extern "C" fn k210_rt_trap(mcause: usize, mepc: usize, mtval: usize, frame: &mut TrapFrame) -> usize {
    const INTERRUPT: usize = 1 << 63;
    if mcause & INTERRUPT != 0 {
        match mcause & 0xff {
            11 => unsafe { k210_external_irq() },
            3 => {
                ipi_ack();
                call_hook(&IPI_HOOK);
            }
            7 => {
                if !call_hook(&TIMER_HOOK) {
                    // nobody owns the timer: park mtimecmp at the end of time
                    unsafe { core::ptr::write_volatile((CLINT + 0x4000 + 8 * hart_id()) as *mut u64, u64::MAX) };
                }
            }
            _ => unsafe { trap_handler(mcause, mepc, mtval) },
        }
        mepc
    } else {
        // 4: load address misaligned, 6: store/AMO address misaligned
        if (mcause == 4 || mcause == 6) && !cfg!(feature = "misaligned-fatal") {
            if let Some(next) = emulate_misaligned(frame, mepc) {
                return next;
            }
        }
        unsafe { trap_handler(mcause, mepc, mtval) }
    }
}
