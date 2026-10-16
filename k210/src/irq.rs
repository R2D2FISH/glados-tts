//! PLIC (SiFive layout, 0x0C00_0000) in M-mode, per hart (context 2 * hart), with one handler table
//! shared by both harts: route each source to one hart by registering it there. No nesting: a
//! handler runs with interrupts off, then the source is completed.
use core::ptr::{read_volatile, write_volatile};

const PLIC: usize = 0x0C00_0000;
const SOURCES: usize = 66;

/// This hart's M-mode PLIC context.
fn ctx() -> usize {
    let h: usize;
    unsafe { core::arch::asm!("csrr {0}, mhartid", out(reg) h) };
    2 * h
}

/// PLIC source numbers (SDK plic.h).
pub mod source {
    pub const I2S0: usize = 5;
    pub const I2S1: usize = 6;
    pub const AI: usize = 25;
    pub const FFT: usize = 26;
    pub const DMA0: usize = 27; // DMA channel n = DMA0 + n
    pub const UARTHS: usize = 33;
}

static mut HANDLERS: [Option<fn()>; SOURCES] = [None; SOURCES];

fn w(off: usize, v: u32) {
    unsafe { write_volatile((PLIC + off) as *mut u32, v) }
}

fn r(off: usize) -> u32 {
    unsafe { read_volatile((PLIC + off) as *const u32) }
}

/// Disable every source for this hart, zero its threshold, enable MEIE + MIE. On hart 0 also zero all
/// priorities (call it there first).
pub fn init() {
    let c = ctx();
    for i in 0..(SOURCES + 31) / 32 {
        w(0x2000 + 0x80 * c + 4 * i, 0);
    }
    if c == 0 {
        for s in 0..SOURCES {
            w(4 * s, 0);
        }
    }
    w(0x20_0000 + 0x1000 * c, 0);
    unsafe {
        core::arch::asm!("csrs mie, {0}", in(reg) 1usize << 11); // MEIE
        core::arch::asm!("csrs mstatus, {0}", in(reg) 1usize << 3); // MIE
    }
}

/// Install `handler` for `src` and enable it at `priority` (1..7) on the calling hart.
pub fn register(src: usize, priority: u32, handler: fn()) {
    unsafe { (*core::ptr::addr_of_mut!(HANDLERS))[src] = Some(handler) };
    w(4 * src, priority);
    let off = 0x2000 + 0x80 * ctx() + 4 * (src / 32);
    w(off, r(off) | 1 << (src % 32));
}

/// Disable `src` on the calling hart.
pub fn disable(src: usize) {
    let off = 0x2000 + 0x80 * ctx() + 4 * (src / 32);
    w(off, r(off) & !(1 << (src % 32)));
}

/// Run `f` with machine interrupts masked.
pub fn free<T>(f: impl FnOnce() -> T) -> T {
    let m: usize;
    unsafe { core::arch::asm!("csrrc {0}, mstatus, {1}", out(reg) m, in(reg) 1usize << 3) };
    let v = f();
    if m & (1 << 3) != 0 {
        unsafe { core::arch::asm!("csrs mstatus, {0}", in(reg) 1usize << 3) };
    }
    v
}

#[no_mangle]
fn k210_external_irq() {
    let c = ctx();
    loop {
        let src = r(0x20_0004 + 0x1000 * c) as usize; // claim
        if src == 0 {
            break;
        }
        if let Some(h) = unsafe { (*core::ptr::addr_of!(HANDLERS)).get(src).copied().flatten() } {
            h();
        }
        w(0x20_0004 + 0x1000 * c, src as u32); // complete
    }
}
