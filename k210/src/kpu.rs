//! KPU (neural network accelerator): one layer at a time, our own layer encoding
//! (glados-tts/tools/k210/kpu.py) instead of kmodels.
//!
//! A layer is 12 u64 words pushed into the layer FIFO; the KPU fetches its BN table, activation table
//! and weights itself, from addresses given as the uncached alias (cached address - 0x4000_0000).
//! Feature maps live in the 2 MiB AI SRAM, addressed in 64-byte lines.
use core::ptr::{read_volatile, write_volatile};

const KPU: usize = 0x4080_0000;
/// AI SRAM through the uncached alias.
pub const AI_RAM: usize = 0x4060_0000;
pub const AI_RAM_LINES: usize = 32768;

fn reg(off: usize) -> *mut u64 {
    (KPU + off) as *mut u64
}

pub fn init() -> u32 {
    let hz = crate::sysctl::pll1_kpu();
    let s = unsafe { &*crate::pac::Sysctl::ptr() };
    s.clk_en_peri().modify(|_, w| w.ai_clk_en().set_bit());
    s.peri_reset().modify(|_, w| w.ai_reset().set_bit());
    crate::delay_us(10);
    s.peri_reset().modify(|_, w| w.ai_reset().clear_bit());
    unsafe {
        write_volatile(reg(0x20), 7); // interrupt_clear
        write_volatile(reg(0x28), 10 | (1 << 4)); // fifo thresholds
        write_volatile(reg(0x40), 1); // eight_bit_mode
        write_volatile(reg(0x18), 7); // mask all
    }
    hz
}

/// Pointer to AI SRAM line `line` (uncached).
pub fn line_ptr(line: usize) -> *mut u8 {
    (AI_RAM + line * 64) as *mut u8
}

/// KPU-visible address of a buffer in main SRAM (its uncached alias).
pub fn bus_addr<T>(p: *const T) -> u32 {
    (crate::dmac::uncached(p as *mut T) as usize) as u32
}

#[derive(Debug)]
pub struct Timeout;

/// Run one layer: `words` from the compiler with blob-relative addresses, `blob` = KPU bus address of
/// the layer's blob (256-aligned). Polls calc_done; returns the cycles it took.
pub fn run_layer(words: &[u64; 12], blob: u32, timeout_us: u64) -> Result<u64, Timeout> {
    let mut w = *words;
    let hi = |v: u64| ((((v >> 32) as u32).wrapping_add(blob)) as u64) << 32 | (v & 0xffff_ffff);
    w[4] = hi(w[4]); // bwsx_base_addr
    w[5] = hi(w[5]); // para_start_addr
    w[7] = hi(w[7]); // active_addr
    w[0] |= 1; // int_en
    w[11] &= !1; // send_data_out = 0: the result stays in AI SRAM
    let c0 = crate::cycles();
    let limit = timeout_us * (crate::sysctl::cpu_hz() as u64 / 1_000_000);
    unsafe {
        write_volatile(reg(0x20), 7);
        write_volatile(reg(0x18), 0b110); // calc_done unmasked
        core::sync::atomic::fence(core::sync::atomic::Ordering::SeqCst);
        for v in w {
            write_volatile(reg(0x00), v);
        }
        // interrupt_status: calc_done latched under the mask, as nncase's IRQ path uses it
        while read_volatile(reg(0x08)) & 1 == 0 {
            if crate::cycles() - c0 > limit {
                write_volatile(reg(0x18), 7);
                return Err(Timeout);
            }
        }
        write_volatile(reg(0x20), 7);
        write_volatile(reg(0x18), 7);
    }
    Ok(crate::cycles() - c0)
}

/// Debug: (interrupt_raw, interrupt_status, interrupt_mask).
pub fn irq_regs() -> (u64, u64, u64) {
    unsafe { (read_volatile(reg(0x10)), read_volatile(reg(0x08)), read_volatile(reg(0x18))) }
}

/// Debug: raw register write.
pub fn write_reg(off: usize, v: u64) {
    unsafe { write_volatile(reg(off), v) }
}
