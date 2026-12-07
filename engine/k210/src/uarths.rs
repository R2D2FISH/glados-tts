//! High-speed UART (pads 4/5 on the Dock, the CH340 console). Clocked from the CPU clock.
//! `print!`/`println!` lock the console (both harts may print); `eprintln!` and `Writer` do not.
use crate::{pac, sysctl};
use core::fmt;
use core::sync::atomic::{AtomicU32, AtomicUsize, Ordering};

static BAUD: AtomicU32 = AtomicU32::new(0);

fn regs() -> &'static pac::uarths::RegisterBlock {
    unsafe { &*pac::Uarths::ptr() }
}

pub fn init(baud: u32) {
    let r = regs();
    BAUD.store(baud, Ordering::Relaxed);
    set_div(baud);
    r.txctrl().write(|w| w.txen().set_bit());
    r.rxctrl().write(|w| w.rxen().set_bit());
}

fn set_div(baud: u32) {
    let div = (sysctl::cpu_hz() + baud / 2) / baud - 1;
    regs().div().write(|w| unsafe { w.div().bits(div as u16) });
}

/// Keep the requested baud rate after a CPU clock change (sysctl::set_cpu_hz).
pub(crate) fn reclock() {
    let baud = BAUD.load(Ordering::Relaxed);
    if baud != 0 {
        set_div(baud);
    }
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

/// Wait until the last byte has left the wire (before changing the baud rate or the CPU clock):
/// with txcnt = 1 the watermark is pending only once the FIFO is empty, then one character time
/// for the shift register.
pub fn flush() {
    let r = regs();
    r.txctrl().modify(|_, w| unsafe { w.txcnt().bits(1) });
    while !r.ip().read().txwm().bit() {}
    crate::delay_us(10_000_000 / baud().max(1) as u64 + 1);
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

// Console lock: the holding hart's id + 1 (0: free). Both harts printing at once interleave and drop
// characters, so `print!`/`println!` hold it for a whole call.
static OWNER: AtomicUsize = AtomicUsize::new(0);

/// Run `f` holding the console lock, with this hart's interrupts masked (an interrupt handler that
/// prints cannot deadlock against its own hart). Reentrant on the holding hart, so a trap or panic
/// that prints from inside a print still gets through.
pub fn locked<R>(f: impl FnOnce() -> R) -> R {
    let me = crate::hart_id() + 1;
    let mstatus: usize;
    unsafe { core::arch::asm!("csrrci {0}, mstatus, 8", out(reg) mstatus) };
    let nested = OWNER.load(Ordering::Relaxed) == me;
    if !nested {
        while OWNER.compare_exchange_weak(0, me, Ordering::Acquire, Ordering::Relaxed).is_err() {
            core::hint::spin_loop();
        }
    }
    let r = f();
    if !nested {
        OWNER.store(0, Ordering::Release);
    }
    if mstatus & 8 != 0 {
        unsafe { core::arch::asm!("csrsi mstatus, 8") };
    }
    r
}

#[doc(hidden)]
pub fn _print(args: fmt::Arguments, newline: bool) {
    use fmt::Write as _;
    locked(|| {
        let _ = Writer.write_fmt(args);
        if newline {
            let _ = Writer.write_str("\n");
        }
    });
}

/// Print to the console (UARTHS), holding the console lock: safe from both harts.
#[macro_export]
macro_rules! print {
    ($($arg:tt)*) => { $crate::uarths::_print(format_args!($($arg)*), false) };
}

/// `print!` plus a newline; one line goes out whole even when both harts print.
#[macro_export]
macro_rules! println {
    () => { $crate::uarths::_print(format_args!(""), true) };
    ($($arg:tt)*) => { $crate::uarths::_print(format_args!($($arg)*), true) };
}

/// Unlocked `println!` for trap and panic handlers that must print whatever the other hart is doing
/// (its output may interleave).
#[macro_export]
macro_rules! eprintln {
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
