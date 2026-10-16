//! Startup for the K210 when the image runs straight from SRAM (no copy: .data is already in place).
//!
//! Hart 0: gp, sp, FPU on, .bss zeroed, trap vector set, then `main()`. Hart 1 parks in `wfi`
//! (it only reaches `_start` when booted from flash; under ISP it stays in the ROM).
//! The binary defines `#[no_mangle] fn main() -> !` and `#[no_mangle] fn trap_handler(mcause, mepc, mtval) -> !`.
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
    la t0, _sbss
    la t1, _ebss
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
    csrr a0, mcause
    csrr a1, mepc
    csrr a2, mtval
    call trap_handler
3:  j 3b
"#
);

extern "C" {
    static _heap_start: u8;
}

/// First free byte after the stack (the rest of SRAM is the program's to use).
pub fn heap_start() -> usize {
    unsafe { &_heap_start as *const u8 as usize }
}
