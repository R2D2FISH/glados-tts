//! Thin, blocking drivers for the K210 on the Maix Dock.
#![no_std]

pub use k210_pac as pac;

pub mod dmac;
pub mod fpioa;
mod fpioa_table;
pub mod gpiohs;
pub mod i2s;
pub mod irq;
pub mod kpu;
pub mod sysctl;
pub mod sha256;
pub mod spi;
pub mod uarths;

pub use fpioa_table::Function;
pub use uarths::print_list;

/// Cycle counter (CPU clock).
#[inline(always)]
pub fn cycles() -> u64 {
    let c: u64;
    unsafe { core::arch::asm!("csrr {0}, mcycle", out(reg) c) };
    c
}

pub fn delay_us(us: u64) {
    let end = cycles() + us * (sysctl::cpu_hz() as u64 / 1_000_000);
    while cycles() < end {}
}
