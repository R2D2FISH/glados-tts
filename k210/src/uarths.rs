//! High-speed UART (pads 4/5 on the Dock, the CH340 console). Clocked from the CPU clock.
use crate::{pac, sysctl};
use core::fmt;

fn regs() -> &'static pac::uarths::RegisterBlock {
    unsafe { &*pac::Uarths::ptr() }
}

pub fn init(baud: u32) {
    let r = regs();
    let div = (sysctl::cpu_hz() + baud / 2) / baud - 1;
    r.div().write(|w| unsafe { w.div().bits(div as u16) });
    r.txctrl().write(|w| w.txen().set_bit());
    r.rxctrl().write(|w| w.rxen().set_bit());
}

/// Actual baud rate after rounding the divider.
pub fn baud() -> u32 {
    sysctl::cpu_hz() / (regs().div().read().div().bits() as u32 + 1)
}

pub fn putc(b: u8) {
    let r = regs();
    while r.txdata().read().full().bit() {}
    r.txdata().write(|w| unsafe { w.data().bits(b) });
}

pub fn write(bytes: &[u8]) {
    for &b in bytes {
        putc(b);
    }
}

/// Non-blocking read. The data register pops on read, so read it once.
pub fn getc() -> Option<u8> {
    let v = regs().rxdata().read();
    if v.empty().bit() { None } else { Some(v.data().bits()) }
}

/// Wait until the transmit FIFO has drained (before changing the baud rate).
pub fn flush() {
    while regs().txdata().read().full().bit() {}
    crate::delay_us(200);
}

pub struct Writer;

impl fmt::Write for Writer {
    fn write_str(&mut self, s: &str) -> fmt::Result {
        for b in s.bytes() {
            if b == b'\n' {
                putc(b'\r');
            }
            putc(b);
        }
        Ok(())
    }
}

#[macro_export]
macro_rules! println {
    ($($arg:tt)*) => {{
        use core::fmt::Write as _;
        let _ = writeln!($crate::uarths::Writer, $($arg)*);
    }};
}

/// Debug helper: "i:count" for every nonzero entry.
pub fn print_list(v: &[u16]) {
    use core::fmt::Write as _;
    for (i, &c) in v.iter().enumerate() {
        if c != 0 {
            let _ = write!(Writer, "{i}:{c} ");
        }
    }
    let _ = writeln!(Writer);
}
