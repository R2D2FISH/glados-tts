//! I2S (DesignWare) as clock master, one channel per direction, DMA through rxdma/txdma.
//! Memory layout seen by the DMAC: one u32 per channel-sample, alternating left, right.
//! Word select: 32 sclk cycles per channel; sclk = PLL2 / ((th + 1) * 2) (call sysctl::pll2_audio first).
use crate::dmac::{self, Burst, Dir, Request, Width};
use crate::{pac, sysctl};
use core::ptr::{read_volatile, write_volatile};

#[derive(Clone, Copy)]
pub enum Dev {
    I2s0 = 0,
    I2s1 = 1,
}

fn base(d: Dev) -> usize {
    0x5025_0000 + 0x1_0000 * d as usize
}

fn reg(d: Dev, off: usize) -> *mut u32 {
    (base(d) + off) as *mut u32
}

fn chreg(d: Dev, ch: usize, off: usize) -> *mut u32 {
    reg(d, 0x20 + 0x40 * ch + off)
}

fn sys() -> &'static pac::sysctl::RegisterBlock {
    unsafe { &*pac::Sysctl::ptr() }
}

/// Clock + reset the block, enable it with both directions off.
pub fn init(d: Dev) {
    let s = sys();
    s.clk_en_cent().modify(|_, w| w.apb0_clk_en().set_bit());
    match d {
        Dev::I2s0 => {
            s.clk_en_peri().modify(|_, w| w.i2s0_clk_en().set_bit());
            s.peri_reset().modify(|_, w| w.i2s0_reset().set_bit());
            crate::delay_us(10);
            s.peri_reset().modify(|_, w| w.i2s0_reset().clear_bit());
        }
        Dev::I2s1 => {
            s.clk_en_peri().modify(|_, w| w.i2s1_clk_en().set_bit());
            s.peri_reset().modify(|_, w| w.i2s1_reset().set_bit());
            crate::delay_us(10);
            s.peri_reset().modify(|_, w| w.i2s1_reset().clear_bit());
        }
    }
    unsafe {
        write_volatile(reg(d, 0x00), 1); // ier
        write_volatile(reg(d, 0x04), 0); // irer
        write_volatile(reg(d, 0x08), 0); // iter
        for ch in 0..4 {
            write_volatile(chreg(d, ch, 0x1c), 0x33); // imr: mask all
            write_volatile(chreg(d, ch, 0x08), 0); // rer
            write_volatile(chreg(d, ch, 0x0c), 0); // ter
        }
    }
}

/// Sample rate for 32-cycle word select; returns the actual rate.
pub fn set_rate(d: Dev, hz: u32) -> u32 {
    let pll2 = sysctl::pll2_hz();
    let div = (pll2 + hz * 64) / (hz * 128); // (th + 1), rounded
    let th = div.max(1) - 1;
    match d {
        Dev::I2s0 => {
            sys().clk_th3().modify(|_, w| unsafe { w.i2s0_clk().bits(th as u16) });
        }
        Dev::I2s1 => {
            sys().clk_th3().modify(|_, w| unsafe { w.i2s1_clk().bits(th as u16) });
        }
    }
    pll2 / (128 * (th + 1))
}

const CCR_BASE: u32 = 2 << 3; // 32 sclk per word, no clock gating; the alignment goes in bits 5..7

/// Frame format (ccr align_mode). The Dock's speaker DAC wants Right: the sample in the last 16 sclk before the
/// word-select edge (Sipeed's examples; standard alignment there is decoded as full-scale noise).
#[derive(Clone, Copy)]
pub enum Align {
    Standard = 1,
    Right = 2,
    Left = 4,
}

/// Receive on channel `ch` with 32-bit words (sign-extended), DMA requests on.
pub fn rx_enable(d: Dev, ch: usize) {
    unsafe {
        write_volatile(chreg(d, ch, 0x08), 0);
        write_volatile(chreg(d, ch, 0x30), 1); // rff flush
        write_volatile(reg(d, 0x14), 1); // rxffr
        write_volatile(chreg(d, ch, 0x10), 5); // rcr wlen 32
        write_volatile(reg(d, 0x10), CCR_BASE | (Align::Standard as u32) << 5 | (1 << 9) | (1 << 11)); // dma_rx_en, sign_expand_en
        write_volatile(reg(d, 0x0c), 1); // cer clken
        write_volatile(chreg(d, ch, 0x28), 3); // rfcr trigger 4
        let _ = read_volatile(chreg(d, ch, 0x20)); // clear overruns
        let _ = read_volatile(chreg(d, ch, 0x24));
        write_volatile(chreg(d, ch, 0x08), 1); // rer
        write_volatile(reg(d, 0x04), 1); // irer
    }
}

/// Transmit on channel `ch` with 16-bit words in 32-cycle slots, DMA requests on.
pub fn tx_enable(d: Dev, ch: usize, align: Align) {
    unsafe {
        write_volatile(chreg(d, ch, 0x0c), 0);
        write_volatile(reg(d, 0x18), 1); // txffr
        write_volatile(chreg(d, ch, 0x34), 1); // tff
        write_volatile(chreg(d, ch, 0x14), 2); // tcr wlen 16
        write_volatile(reg(d, 0x10), CCR_BASE | (align as u32) << 5 | (1 << 8)); // dma_tx_en
        write_volatile(reg(d, 0x0c), 1);
        write_volatile(chreg(d, ch, 0x2c), 3); // tfcr trigger 4
        write_volatile(chreg(d, ch, 0x0c), 1); // ter
        write_volatile(reg(d, 0x08), 1); // iter
    }
}

/// Start a DMA capture of `words` u32 (L, R interleaved) into `buf` (pass the uncached alias).
pub fn rx_dma(d: Dev, dma_ch: u8, buf: *mut u32, words: usize) {
    let req = match d { Dev::I2s0 => Request::I2s0Rx, Dev::I2s1 => Request::I2s1Rx };
    dmac::start(dma_ch, Dir::PeriphToMem(req), base(d) + 0x1c0, buf as usize, false, true, Width::B32, Burst::M1, words);
}

/// Start a DMA playback of `words` u32 (L, R interleaved, sample in the low 16 bits).
pub fn tx_dma(d: Dev, dma_ch: u8, buf: *const u32, words: usize) {
    let req = match d { Dev::I2s0 => Request::I2s0Tx, Dev::I2s1 => Request::I2s1Tx };
    dmac::start(dma_ch, Dir::MemToPeriph(req), buf as usize, base(d) + 0x1c8, true, false, Width::B32, Burst::M1, words);
}

/// Read and clear the receive-overrun flag of channel `ch` (true = samples were lost).
pub fn rx_overrun(d: Dev, ch: usize) -> bool {
    unsafe {
        let isr = read_volatile(chreg(d, ch, 0x18));
        let _ = read_volatile(chreg(d, ch, 0x20)); // ror: reading clears
        isr & 0x2 != 0
    }
}
