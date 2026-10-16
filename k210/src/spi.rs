//! SPI1 master (DesignWare SSI), standard mode, 8-bit frames, full duplex through the 32-deep FIFOs.
//! Chip select is a GPIOHS line driven by software (`Spi1Device`), so the SSI's own SS stays unrouted.
use crate::{gpiohs, pac, sysctl};
use embedded_hal::spi::{ErrorType, Operation, SpiDevice};

const FIFO: usize = 32;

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
    set_hz(hz);
    r.ser().write(|w| unsafe { w.bits(1) });
    r.ssienr().write(|w| unsafe { w.bits(1) });
}

/// Set the bit rate (rounded down to an even divider >= 2); returns the actual rate.
pub fn set_hz(hz: u32) -> u32 {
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
                Operation::Read(buf) => xfer(buf.len(), None, Some(buf)),
                Operation::Write(buf) => xfer(buf.len(), Some(buf), None),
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
