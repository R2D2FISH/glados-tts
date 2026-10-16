//! Startup for the K210 when the image runs straight from SRAM (no copy: .data is already in place).
//!
//! Hart 0: gp, sp, FPU on, .bss zeroed (uncached, see below), trap vector set, then `main()`. Hart 1 parks in `wfi`
//! (it only reaches `_start` when booted from flash; under ISP it stays in the ROM).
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
    li t2, 0x40000000
    sub t0, t0, t2
    sub t1, t1, t2
1:  bgeu t0, t1, 2f
    sd zero, 0(t0)
    addi t0, t0, 8
    j 1b
2:  la t0, _trap
    csrw mtvec, t0
    call main
9:  wfi
    j 9b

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
"#
);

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
    if mcause & INTERRUPT != 0 && mcause & 0xff == 11 {
        unsafe { k210_external_irq() };
    } else {
        unsafe { trap_handler(mcause, mepc, mtval) }
    }
}
