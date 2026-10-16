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

/// AI SRAM map layout for width `w`: (channels per 64-byte line, lines per row, byte pitch between
/// the channels sharing a line).
pub const fn layout(w: usize) -> (usize, usize, usize) {
    if w <= 16 {
        (4, 1, 16)
    } else if w <= 32 {
        (2, 1, 32)
    } else {
        (1, w.div_ceil(64), 64)
    }
}

/// Lines taken by a [c, h, w] map.
pub const fn map_lines(c: usize, h: usize, w: usize) -> usize {
    let (g, row_len, _) = layout(w);
    let per = if c < g { c } else { g };
    row_len * h * c.div_ceil(per)
}

/// Byte offset of (channel, y, x) in a map of height `h`, width `w`.
pub const fn offset(c: usize, y: usize, x: usize, h: usize, w: usize) -> usize {
    let (g, row_len, pitch) = layout(w);
    (c / g) * row_len * h * 64 + (c % g) * pitch + y * row_len * 64 + x
}

/// A compiled layer run at map height `h` (at most the compiled height, so the maps keep their
/// compiled AI SRAM addresses): patches the height, the per-channel line strides and the DMA sizes.
pub fn with_height(words: &[u64; 12], h: usize) -> [u64; 12] {
    let mut w = *words;
    let h = h as u64;
    let wid = (w[3] & 0x3ff) + 1;
    let c_out = ((w[2] >> 32) & 0x3ff) + 1;
    let (rl_in, rl_out) = ((w[7] >> 16) & 0xf, (w[8] >> 16) & 0xf);
    w[3] = (w[3] & !(0x1ff << 10) & !(0x1ff << 42)) | (h - 1) << 10 | (h - 1) << 42;
    w[7] = (w[7] & !0x7fff) | rl_in * h;
    w[8] = (w[8] & !0x7fff) | rl_out * h;
    w[11] = (w[11] & 0xffff) | (wid * h - 1) << 16 | (wid * h * c_out - 1) << 32;
    w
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

/// Layer FIFO burst: the SDK never queues more than 12 layers at once.
pub const BURST: usize = 12;

/// `words` with its blob-relative addresses made absolute; int_en only if `last` (the KPU raises
/// calc_done when that layer finishes), result kept in AI SRAM (send_data_out = 0).
fn patch(words: &[u64; 12], blob: u32, last: bool) -> [u64; 12] {
    let mut w = *words;
    let hi = |v: u64| ((((v >> 32) as u32).wrapping_add(blob)) as u64) << 32 | (v & 0xffff_ffff);
    w[4] = hi(w[4]); // bwsx_base_addr
    w[5] = hi(w[5]); // para_start_addr
    w[7] = hi(w[7]); // active_addr
    w[0] = (w[0] & !1) | last as u64;
    w[11] &= !1;
    w
}

/// Run one layer: `words` from the compiler with blob-relative addresses, `blob` = KPU bus address of
/// the layer's blob (256-aligned). Polls calc_done; returns the cycles it took.
pub fn run_layer(words: &[u64; 12], blob: u32, timeout_us: u64) -> Result<u64, Timeout> {
    run_chain(core::slice::from_ref(words), blob, timeout_us)
}

/// Run a chain of layers that pass their maps through AI SRAM (dst of one = src of the next), all
/// sharing one blob, one layer at a time: calc_done latches after EVERY layer whatever int_en says
/// (checked on the board), so it cannot mark the end of a queued burst. The result stays in AI SRAM;
/// for a burst use run_chain_dma.
pub fn run_chain(layers: &[[u64; 12]], blob: u32, timeout_us: u64) -> Result<u64, Timeout> {
    let c0 = crate::cycles();
    let limit = timeout_us * (crate::sysctl::cpu_hz() as u64 / 1_000_000);
    for l in layers {
        unsafe {
            write_volatile(reg(0x20), 7);
            write_volatile(reg(0x18), 0b110); // calc_done unmasked
            core::sync::atomic::fence(core::sync::atomic::Ordering::SeqCst);
            for v in patch(l, blob, true) {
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
    }
    Ok(crate::cycles() - c0)
}

/// Run a chain whose last layer streams its output map to `out` by DMA channel `ch` (SDK burst mode):
/// the DMA's end is the chain's end. `out_bytes` = C*H*W of the last map (the stream is compact,
/// channel-major); `out` must be 8-aligned with room for `out_bytes` rounded up to 8, accessed by the
/// CPU only uncached. Bursts of BURST layers, the next pushed once the FIFO reports almost empty.
pub fn run_chain_dma(layers: &[[u64; 12]], blob: u32, ch: u8, out: *mut u8, out_bytes: usize, timeout_us: u64) -> Result<u64, Timeout> {
    use crate::dmac;
    let c0 = crate::cycles();
    let limit = timeout_us * (crate::sysctl::cpu_hz() as u64 / 1_000_000);
    let expired = || crate::cycles() - c0 > limit;
    unsafe {
        write_volatile(reg(0x20), 7);
        write_volatile(reg(0x18), 7);
    }
    dmac::start(ch, dmac::Dir::PeriphToMem(dmac::Request::AiRx), KPU + 0x30, dmac::uncached(out) as usize, false, true,
                dmac::Width::B64, dmac::Burst::M8, out_bytes.div_ceil(8));
    let n = layers.len();
    for (b, burst) in layers.chunks(BURST).enumerate() {
        if b > 0 {
            // layer_cfg_almost_empty (raw: it is masked)
            while unsafe { read_volatile(reg(0x10)) } & 2 == 0 {
                if expired() {
                    return Err(Timeout);
                }
            }
            unsafe { write_volatile(reg(0x20), 2) };
        }
        for (i, l) in burst.iter().enumerate() {
            let last = b * BURST + i + 1 == n;
            let mut w = patch(l, blob, false);
            w[11] |= last as u64; // send_data_out
            for v in w {
                unsafe { write_volatile(reg(0x00), v) };
            }
        }
    }
    while dmac::busy(ch) {
        if expired() {
            return Err(Timeout);
        }
    }
    dmac::wait(ch);
    unsafe { write_volatile(reg(0x20), 7) };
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
