//! Startup for the K210 when the image runs straight from SRAM (no copy: .data is already in place).
//!
//! Hart 0: gp, sp, FPU on, .bss zeroed (uncached, see below), trap vector set, then `main()`.
//! Hart 1: gp, its own stack (`.stack1`), FPU on, trap vector, MSIE; then it sleeps in `wfi` until hart 0
//! publishes an entry point with `start_hart1` and sends it a software interrupt. Booted from flash
//! both harts enter `_start`; loaded over ISP, hart 1 waits in the boot ROM and the same IPI is what
//! should release it to the image start (to be confirmed on the board).
//! Software (IPI) and timer interrupts go to hooks set with `set_ipi_hook` / `set_timer_hook` (the
//! hook runs on the hart that took the interrupt; the IPI is already acknowledged).
//! Feature `qemu`: QEMU `virt` (no 0x4000_0000 uncached alias; caches are not modelled).
//! The binary defines `#[no_mangle] fn main() -> !` and `#[no_mangle] fn trap_handler(mcause, mepc, mtval) -> !`
//! (exceptions). Machine external interrupts go to `k210_external_irq()` (provided by the k210 crate,
//! which claims the PLIC source and runs the registered handler); the trap entry saves all
//! caller-saved integer and FP registers, so handlers may use floats.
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
2:  la t0, _trap
    csrw mtvec, t0
    call main
8:  wfi
    j 8b
9:  .option push
    .option norelax
    la gp, __global_pointer$
    .option pop
    la sp, _stack1_top
    li t0, 0x2000
    csrs mstatus, t0
    fscsr zero
    la t0, _trap
    csrw mtvec, t0
    li t0, 8                /* MSIE: an IPI ends the wfi (mstatus.MIE stays off) */
    csrs mie, t0
    call k210_rt_hart1
    j 8b

    .section .text.trap, "ax"
    .align 4
_trap:
    addi sp, sp, -304
    sd ra, 0(sp)
    sd t0, 8(sp)
    sd t1, 16(sp)
    sd t2, 24(sp)
    sd a0, 32(sp)
    sd a1, 40(sp)
    sd a2, 48(sp)
    sd a3, 56(sp)
    sd a4, 64(sp)
    sd a5, 72(sp)
    sd a6, 80(sp)
    sd a7, 88(sp)
    sd t3, 96(sp)
    sd t4, 104(sp)
    sd t5, 112(sp)
    sd t6, 120(sp)
    fsd ft0, 128(sp)
    fsd ft1, 136(sp)
    fsd ft2, 144(sp)
    fsd ft3, 152(sp)
    fsd ft4, 160(sp)
    fsd ft5, 168(sp)
    fsd ft6, 176(sp)
    fsd ft7, 184(sp)
    fsd fa0, 192(sp)
    fsd fa1, 200(sp)
    fsd fa2, 208(sp)
    fsd fa3, 216(sp)
    fsd fa4, 224(sp)
    fsd fa5, 232(sp)
    fsd fa6, 240(sp)
    fsd fa7, 248(sp)
    fsd ft8, 256(sp)
    fsd ft9, 264(sp)
    fsd ft10, 272(sp)
    fsd ft11, 280(sp)
    frcsr t0
    sd t0, 288(sp)
    csrr a0, mcause
    csrr a1, mepc
    csrr a2, mtval
    call k210_rt_trap
    ld t0, 288(sp)
    fscsr t0
    fld ft0, 128(sp)
    fld ft1, 136(sp)
    fld ft2, 144(sp)
    fld ft3, 152(sp)
    fld ft4, 160(sp)
    fld ft5, 168(sp)
    fld ft6, 176(sp)
    fld ft7, 184(sp)
    fld fa0, 192(sp)
    fld fa1, 200(sp)
    fld fa2, 208(sp)
    fld fa3, 216(sp)
    fld fa4, 224(sp)
    fld fa5, 232(sp)
    fld fa6, 240(sp)
    fld fa7, 248(sp)
    fld ft8, 256(sp)
    fld ft9, 264(sp)
    fld ft10, 272(sp)
    fld ft11, 280(sp)
    ld ra, 0(sp)
    ld t0, 8(sp)
    ld t1, 16(sp)
    ld t2, 24(sp)
    ld a0, 32(sp)
    ld a1, 40(sp)
    ld a2, 48(sp)
    ld a3, 56(sp)
    ld a4, 64(sp)
    ld a5, 72(sp)
    ld a6, 80(sp)
    ld a7, 88(sp)
    ld t3, 96(sp)
    ld t4, 104(sp)
    ld t5, 112(sp)
    ld t6, 120(sp)
    addi sp, sp, 304
    mret
"#,
    alias = const ALIAS,
);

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
/// does); its stack is `.stack1` (`_stack1_size`, default 64 KiB).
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

#[no_mangle]
extern "C" fn k210_rt_trap(mcause: usize, mepc: usize, mtval: usize) {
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
    } else {
        unsafe { trap_handler(mcause, mepc, mtval) }
    }
}
