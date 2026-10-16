//! DesignWare AXI DMA controller: 6 channels, 64-bit registers at 0x5000_0000.
//! Single-block transfers, completion by polling the channel-enable bit (hardware clears it).
//! Peripheral handshakes are routed per channel through sysctl dma_sel0/1.
//!
//! Cache: the CPU's data cache is not coherent with the DMAC. Buffers the DMAC touches must be
//! accessed by the CPU only through the uncached SRAM alias (`uncached()`), or not at all.
use core::ptr::{read_volatile, write_volatile};

const BASE: usize = 0x5000_0000;
const SYSCTL: usize = 0x5044_0000;

/// Peripheral request lines (sysctl dma_sel values).
#[derive(Clone, Copy, PartialEq)]
#[repr(u8)]
pub enum Request {
    Ssi0Rx = 0,
    Ssi0Tx = 1,
    Ssi1Rx = 2,
    Ssi1Tx = 3,
    ShaRx = 21,
    AiRx = 22,
    I2s0Tx = 25,
    I2s0Rx = 26,
    I2s1Tx = 27,
    I2s1Rx = 28,
}

#[derive(Clone, Copy, PartialEq)]
pub enum Dir {
    MemToMem,
    MemToPeriph(Request),
    PeriphToMem(Request),
}

#[derive(Clone, Copy)]
#[repr(u64)]
pub enum Width {
    B8 = 0,
    B16 = 1,
    B32 = 2,
    B64 = 3,
}

/// Burst length in items: 1, 4, 8, 16, 32 ... (encoded 0, 1, 2, 3, 4).
#[derive(Clone, Copy)]
#[repr(u64)]
pub enum Burst {
    M1 = 0,
    M4 = 1,
    M8 = 2,
    M16 = 3,
}

fn r(off: usize) -> *mut u64 {
    (BASE + off) as *mut u64
}

fn ch(n: u8, off: usize) -> *mut u64 {
    r(0x100 + 0x100 * n as usize + off)
}

/// Map a cached SRAM address (0x8000_0000..) to its uncached alias (0x4000_0000..).
pub fn uncached<T>(p: *mut T) -> *mut T {
    let a = p as usize;
    if (0x8000_0000..0x8080_0000).contains(&a) { (a - 0x4000_0000) as *mut T } else { p }
}

pub fn init() {
    unsafe {
        let peri = (SYSCTL + 0x2c) as *mut u32;
        write_volatile(peri, read_volatile(peri) | 1 << 1); // dma_clk_en
        write_volatile(r(0x58), 1); // reset
        while read_volatile(r(0x58)) & 1 != 0 {}
        write_volatile(r(0x38), 0x1f); // com_intclear
        write_volatile(r(0x10), 0); // cfg off
        while read_volatile(r(0x10)) != 0 {}
        for n in 0..6 {
            write_volatile(ch(n, 0x80), 0); // intstatus_en
            write_volatile(ch(n, 0x98), 0xffff_ffff);
        }
        write_volatile(r(0x10), 3); // dmac_en | int_en
    }
}

fn select(n: u8, req: Request) {
    unsafe {
        let (reg, shift) = if n < 5 { (SYSCTL + 0x64, 6 * n as u32) } else { (SYSCTL + 0x68, 0) };
        let p = reg as *mut u32;
        write_volatile(p, (read_volatile(p) & !(0x3f << shift)) | ((req as u32) << shift));
    }
}

pub fn busy(n: u8) -> bool {
    unsafe { read_volatile(r(0x18)) & (1 << n) != 0 }
}

pub fn wait(n: u8) {
    while busy(n) {}
    unsafe { write_volatile(ch(n, 0x98), 0xffff_ffff) };
    core::sync::atomic::fence(core::sync::atomic::Ordering::SeqCst);
}

/// Start one block transfer of `count` items of `width`. Addresses are bus addresses
/// (use `uncached()` for SRAM buffers). `src_inc`/`dst_inc`: increment the address per item.
#[allow(clippy::too_many_arguments)]
pub fn start(n: u8, dir: Dir, src: usize, dst: usize, src_inc: bool, dst_inc: bool, width: Width, burst: Burst, count: usize) {
    assert!(n < 6 && count > 0);
    core::sync::atomic::fence(core::sync::atomic::Ordering::SeqCst);
    unsafe {
        write_volatile(ch(n, 0x98), 0xffff_ffff);
        write_volatile(r(0x18), 1 << (n + 8)); // ch_en = 0 (write-enabled)
        while busy(n) {}
        let (flow, hs_src, hs_dst) = match dir {
            Dir::MemToMem => (0u64, 1u64, 1u64),
            Dir::MemToPeriph(req) => {
                select(n, req);
                (1, 1, 0)
            }
            Dir::PeriphToMem(req) => {
                select(n, req);
                (2, 0, 1)
            }
        };
        let mut cfg = read_volatile(ch(n, 0x20));
        cfg &= !(0xf | (0x7 << 32) | (0x3 << 35) | (0xf << 39) | (0xf << 44));
        cfg |= (flow << 32) | (hs_src << 35) | (hs_dst << 36) | ((n as u64) << 39) | ((n as u64) << 44);
        write_volatile(ch(n, 0x20), cfg);
        write_volatile(ch(n, 0x00), src as u64);
        write_volatile(ch(n, 0x08), dst as u64);
        let mut ctl = read_volatile(ch(n, 0x18));
        ctl &= !(0x1 | 0x4 | 0x10 | 0x40 | (0x7 << 8) | (0x7 << 11) | (0xf << 14) | (0xf << 18));
        ctl |= 1 << 2; // dms = master 2
        ctl |= if src_inc { 0 } else { 1 << 4 };
        ctl |= if dst_inc { 0 } else { 1 << 6 };
        ctl |= (width as u64) << 8 | (width as u64) << 11 | (burst as u64) << 14 | (burst as u64) << 18;
        write_volatile(ch(n, 0x18), ctl);
        write_volatile(ch(n, 0x10), count as u64 - 1);
        write_volatile(r(0x10), 3);
        write_volatile(r(0x18), (1 << n) | (1 << (n + 8)));
    }
}

/// Copy `len` bytes (multiple of 8, 8-byte aligned) memory to memory and wait.
pub fn memcpy(n: u8, dst: *mut u8, src: *const u8, len: usize) {
    start(n, Dir::MemToMem, uncached(src as *mut u8) as usize, uncached(dst) as usize, true, true, Width::B64, Burst::M4, len / 8);
    wait(n);
}

/// Raise the channel's interrupt (PLIC source irq::source::DMA0 + n) at the end of each block.
pub fn enable_block_irq(n: u8) {
    unsafe {
        write_volatile(ch(n, 0x98), 0xffff_ffff);
        write_volatile(ch(n, 0x80), 0x2); // intstatus_en: block transfer done
        write_volatile(ch(n, 0x90), 0x2); // intsignal_en
    }
}

/// Acknowledge the channel's interrupt (call from its handler).
pub fn clear_irq(n: u8) {
    unsafe { write_volatile(ch(n, 0x98), 0xffff_ffff) };
}
