//! SPI1 master (DesignWare SSI), standard mode, 8-bit frames, full duplex through the 32-deep FIFOs.
//! Chip select is a GPIOHS line driven by software (`Spi1Device`), so the SSI's own SS stays unrouted.
//! Transfers of DMA_MIN bytes or more go through the DMAC (channel DMA_CH): receive-only mode for reads
//! (clocking out 0xFF), transmit-only mode for writes; the FIFO loop only handles short command bytes.
use crate::dmac::{self, Burst, Dir, Request, Width};
use crate::{gpiohs, pac, sysctl};
use embedded_hal::spi::{ErrorType, Operation, SpiDevice};

const FIFO: usize = 32;
const DMA_MIN: usize = 64;
const DMA_CH: u8 = 0;
const DR: usize = 0x5300_0060; // SPI1 dr[0]
/// DMA landing buffers sit on cache-line boundaries: at a 4-byte-aligned address (where the linker
/// happened to put them in kpunet) the receive DMA never completed.
#[repr(C, align(64))]
struct Frames<const N: usize>([u32; N]);

/// One u32 per 8-bit frame (the FIFO takes one register write per frame).
static mut BOUNCE: Frames<512> = Frames([0; 512]);

fn bounce() -> *mut u32 {
    dmac::uncached(core::ptr::addr_of_mut!(BOUNCE) as *mut u32)
}

fn set_mode(tmod: u32, dmacr: u32, frames: usize) {
    let r = regs();
    r.ssienr().write(|w| unsafe { w.bits(0) });
    r.ctrlr0().write(|w| unsafe { w.bits((7 << 16) | (tmod << 8)) });
    r.ctrlr1().write(|w| unsafe { w.bits(frames.saturating_sub(1) as u32) });
    r.dmacr().write(|w| unsafe { w.bits(dmacr) });
    r.ssienr().write(|w| unsafe { w.bits(1) });
}

/// Receive `buf.len()` bytes while sending 0xFF (receive-only mode clocks MOSI idle-high).
fn rx_dma(buf: &mut [u8]) {
    for chunk in buf.chunks_mut(512) {
        let n = chunk.len();
        set_mode(2, 1, n);
        dmac::start(DMA_CH, Dir::PeriphToMem(Request::Ssi1Rx), DR, bounce() as usize, false, true, Width::B32, Burst::M1, n);
        regs().dr(0).write(|w| unsafe { w.bits(0xffff_ffff) }); // starts the clock
        dmac::wait(DMA_CH);
        let b = bounce();
        for (i, d) in chunk.iter_mut().enumerate() {
            *d = unsafe { b.add(i).read_volatile() } as u8;
        }
    }
    set_mode(0, 0, 0);
}

/// Transmit `buf`, discarding the input.
fn tx_dma(buf: &[u8]) {
    let r = regs();
    for chunk in buf.chunks(512) {
        let b = bounce();
        for (i, &d) in chunk.iter().enumerate() {
            unsafe { b.add(i).write_volatile(d as u32) };
        }
        set_mode(1, 2, chunk.len());
        dmac::start(DMA_CH, Dir::MemToPeriph(Request::Ssi1Tx), b as usize, DR, true, false, Width::B32, Burst::M4, chunk.len());
        dmac::wait(DMA_CH);
        while r.sr().read().bits() & 0x5 != 0x4 {} // TX FIFO empty, not busy
    }
    set_mode(0, 0, 0);
}

fn regs() -> &'static pac::spi0::RegisterBlock {
    unsafe { &*pac::Spi1::ptr() }
}

fn sys() -> &'static pac::sysctl::RegisterBlock {
    unsafe { &*pac::Sysctl::ptr() }
}

/// SPI1 source clock: PLL0 / ((threshold + 1) * 2).
pub fn source_hz() -> u32 {
    sysctl::pll0_hz() / ((sys().clk_th1().read().spi1_clk().bits() as u32 + 1) * 2)
}

/// Enable clocks, reset, configure mode 0 / 8 bit / transmit+receive.
pub fn init(hz: u32) {
    let s = sys();
    s.clk_en_cent().modify(|_, w| w.apb2_clk_en().set_bit());
    s.clk_en_peri().modify(|_, w| w.spi1_clk_en().set_bit());
    s.clk_th1().modify(|_, w| unsafe { w.spi1_clk().bits(0) });
    s.peri_reset().modify(|_, w| w.spi1_reset().set_bit());
    crate::delay_us(10);
    s.peri_reset().modify(|_, w| w.spi1_reset().clear_bit());
    let r = regs();
    r.ssienr().write(|w| unsafe { w.bits(0) });
    r.imr().write(|w| unsafe { w.bits(0) });
    r.dmacr().write(|w| unsafe { w.bits(0) });
    r.ser().write(|w| unsafe { w.bits(0) });
    // work_mode 0 (CPOL/CPHA 0) << 6, tmod 0 (transmit+receive) << 8, dfs (8-1) << 16, standard frame << 21
    r.ctrlr0().write(|w| unsafe { w.bits(7 << 16) });
    r.spi_ctrlr0().write(|w| unsafe { w.bits(0) });
    r.endian().write(|w| unsafe { w.bits(0) });
    r.dmatdlr().write(|w| unsafe { w.bits(0x10) });
    r.dmardlr().write(|w| unsafe { w.bits(0) });
    set_hz(hz);
    r.ser().write(|w| unsafe { w.bits(1) });
    r.ssienr().write(|w| unsafe { w.bits(1) });
}

static HZ: core::sync::atomic::AtomicU32 = core::sync::atomic::AtomicU32::new(0);

/// Re-derive the divider for the last requested rate after a CPU / PLL0 change.
pub(crate) fn reclock() {
    let hz = HZ.load(core::sync::atomic::Ordering::Relaxed);
    if hz != 0 {
        set_hz(hz);
    }
}

/// The last rate requested with `set_hz` (0 before `init`).
pub fn requested_hz() -> u32 {
    HZ.load(core::sync::atomic::Ordering::Relaxed)
}

/// Set the bit rate (rounded down to an even divider >= 2); returns the actual rate.
pub fn set_hz(hz: u32) -> u32 {
    HZ.store(hz, core::sync::atomic::Ordering::Relaxed);
    let r = regs();
    let div = (source_hz().div_ceil(hz).max(2) + 1) & !1;
    let en = r.ssienr().read().bits();
    r.ssienr().write(|w| unsafe { w.bits(0) });
    r.baudr().write(|w| unsafe { w.bits(div.min(65534)) });
    r.ssienr().write(|w| unsafe { w.bits(en) });
    source_hz() / div
}

/// Full duplex: send `tx` (or 0xFF when None), store received bytes in `rx` (or drop them).
fn xfer(len: usize, tx: Option<&[u8]>, mut rx: Option<&mut [u8]>) {
    let r = regs();
    let mut done = 0;
    while done < len {
        let n = (len - done).min(FIFO);
        for i in 0..n {
            let b = tx.map_or(0xFF, |t| t[done + i]);
            r.dr(0).write(|w| unsafe { w.bits(b as u32) });
        }
        let mut got = 0;
        while got < n {
            if r.rxflr().read().bits() > 0 {
                let b = r.dr(0).read().bits() as u8;
                if let Some(buf) = rx.as_deref_mut() {
                    buf[done + got] = b;
                }
                got += 1;
            }
        }
        done += n;
    }
}

/// SPI1 plus a GPIOHS chip select: an embedded-hal `SpiDevice`.
pub struct Spi1Device {
    pub cs: u8,
}

impl Spi1Device {
    pub fn new(cs_gpiohs: u8) -> Self {
        gpiohs::set_output(cs_gpiohs);
        gpiohs::write(cs_gpiohs, true);
        Self { cs: cs_gpiohs }
    }
}

impl ErrorType for Spi1Device {
    type Error = core::convert::Infallible;
}

impl SpiDevice for Spi1Device {
    fn transaction(&mut self, ops: &mut [Operation<'_, u8>]) -> Result<(), Self::Error> {
        gpiohs::write(self.cs, false);
        for op in ops {
            match op {
                Operation::Read(buf) if buf.len() >= DMA_MIN => rx_dma(buf),
                Operation::Read(buf) => xfer(buf.len(), None, Some(buf)),
                Operation::Write(buf) if buf.len() >= DMA_MIN => tx_dma(buf),
                Operation::Write(buf) => xfer(buf.len(), Some(buf), None),
                Operation::TransferInPlace(buf) if buf.len() >= DMA_MIN && buf.iter().all(|&b| b == 0xFF) => rx_dma(buf),
                Operation::Transfer(rd, wr) => {
                    let n = rd.len().max(wr.len());
                    let common = rd.len().min(wr.len());
                    xfer(common, Some(&wr[..common]), Some(&mut rd[..common]));
                    if n > common {
                        if rd.len() > common { xfer(n - common, None, Some(&mut rd[common..])) } else { xfer(n - common, Some(&wr[common..]), None) }
                    }
                }
                Operation::TransferInPlace(buf) => {
                    for chunk in buf.chunks_mut(FIFO) {
                        let mut tmp = [0u8; FIFO];
                        tmp[..chunk.len()].copy_from_slice(chunk);
                        xfer(chunk.len(), Some(&tmp[..chunk.len()]), Some(chunk));
                    }
                }
                Operation::DelayNs(ns) => crate::delay_us((*ns as u64).div_ceil(1000)),
            }
        }
        gpiohs::write(self.cs, true);
        Ok(())
    }
}

/// embedded-hal delay on the cycle counter.
pub struct Delay;

impl embedded_hal::delay::DelayNs for Delay {
    fn delay_ns(&mut self, ns: u32) {
        let end = crate::cycles() + (ns as u64 * sysctl::cpu_hz() as u64).div_ceil(1_000_000_000);
        while crate::cycles() < end {}
    }
}

/// Clock out `bytes` of 0xFF with every chip select high (SD cards need >= 74 clocks before CMD0).
pub fn idle_clocks(bytes: usize) {
    xfer(bytes, None, None);
}

// Bus-level calls for protocols that drive chip select themselves (dock::sd's multi-block reads).

/// Receive `buf.len()` bytes while clocking out 0xFF (DMA from DMA_MIN bytes up).
pub fn read(buf: &mut [u8]) {
    if buf.len() >= DMA_MIN {
        rx_dma(buf)
    } else {
        xfer(buf.len(), None, Some(buf))
    }
}

/// Transmit `buf`, discarding the input.
pub fn write(buf: &[u8]) {
    if buf.len() >= DMA_MIN {
        tx_dma(buf)
    } else {
        xfer(buf.len(), Some(buf), None)
    }
}

/// Send one byte, return the byte received with it.
pub fn byte(out: u8) -> u8 {
    let mut b = [0u8];
    xfer(1, Some(&[out]), Some(&mut b));
    b[0]
}

// Overlapped receive for block protocols: DMA one block into a landing slot while the CPU drains the
// other (dock::sd's CMD18 reads: data + CRC of block n arrive while block n - 1 is copied and checked).

/// Frames per landing slot: a 512-byte block, its 2 CRC bytes, room to spare.
pub const RX_SLOT: usize = 516;
static mut RX: [Frames<RX_SLOT>; 2] = [Frames([0; RX_SLOT]), Frames([0; RX_SLOT])];

fn slot(s: usize) -> *mut u32 {
    dmac::uncached(unsafe { core::ptr::addr_of_mut!(RX[s]) } as *mut u32)
}

/// Start receiving `n` frames (clocking out 0xFF) into landing slot `s` (0 or 1); returns at once.
pub fn rx_begin(s: usize, n: usize) {
    assert!(s < 2 && n > 0 && n <= RX_SLOT);
    set_mode(2, 1, n);
    dmac::start(DMA_CH, Dir::PeriphToMem(Request::Ssi1Rx), DR, slot(s) as usize, false, true, Width::B32, Burst::M1, n);
    regs().dr(0).write(|w| unsafe { w.bits(0xffff_ffff) }); // starts the clock
}

/// Wait for the `rx_begin` transfer, then return to transmit+receive mode for byte calls.
pub fn rx_wait() {
    dmac::wait(DMA_CH);
    set_mode(0, 0, 0);
}

/// Copy frames `from..from + out.len()` of slot `s` (after `rx_wait`).
pub fn rx_copy(s: usize, from: usize, out: &mut [u8]) {
    let p = slot(s);
    for (i, d) in out.iter_mut().enumerate() {
        *d = unsafe { p.add(from + i).read_volatile() } as u8;
    }
}

static RX_DELAY: core::sync::atomic::AtomicU32 = core::sync::atomic::AtomicU32::new(0);

pub fn rx_delay() -> u8 {
    RX_DELAY.load(core::sync::atomic::Ordering::Relaxed) as u8
}

/// RX sample delay in source-clock cycles (DesignWare RX_SAMPLE_DLY): moves the MISO sampling point
/// later, for fast bit rates where the card's output arrives late in the bit.
pub fn set_rx_delay(cycles: u8) {
    RX_DELAY.store(cycles as u32, core::sync::atomic::Ordering::Relaxed);
    let r = regs();
    let en = r.ssienr().read().bits();
    r.ssienr().write(|w| unsafe { w.bits(0) });
    r.rx_sample_delay().write(|w| unsafe { w.bits(cycles as u32) });
    r.ssienr().write(|w| unsafe { w.bits(en) });
}
