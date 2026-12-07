//! The on-device G2P (../g2p) on QEMU `virt`, for accuracy and memory (not timing): G2P.BIN + TEXT.TXT (raw
//! lines: normalized here too) built in, each line's IPA and tokens dumped on the console for glados-tts `tools/k210/g2p_check.py --sim`,
//! which writes the inputs and checks the dump against the host frontend.
//!
//!     python -m tools.k210.g2p_check --books BOOK ... --sim SIM_DIR                     # writes G2P.BIN, TEXT.TXT
//!     G2PSIM_DIR=SIM_DIR cargo build --release -p g2psim (lp64f flags as in the README)
//!     qemu-system-riscv64 -machine virt -smp 2 -m 64M -bios none -nographic -kernel .../g2psim > SIM_DIR/dump.txt
//!     python -m tools.k210.g2p_check --books BOOK ... --sim SIM_DIR --check
#![no_std]
#![no_main]

use core::fmt::Write;
use k210 as _;
use k210_rt as _;

struct W;
impl Write for W {
    fn write_str(&mut self, s: &str) -> core::fmt::Result {
        for b in s.bytes() {
            unsafe {
                while core::ptr::read_volatile(0x1000_0005 as *const u8) & 0x20 == 0 {}
                core::ptr::write_volatile(0x1000_0000 as *mut u8, b);
            }
        }
        Ok(())
    }
}

fn exit(code: u32) -> ! {
    unsafe { core::ptr::write_volatile(0x10_0000 as *mut u32, if code == 0 { 0x5555 } else { (code << 16) | 0x3333 }) };
    loop {}
}

#[repr(C, align(64))]
struct Al<T: ?Sized>(T);
static G2P: &Al<[u8]> = &Al(*include_bytes!(concat!(env!("G2PSIM_DIR"), "/G2P.BIN")));
static TEXT: &[u8] = include_bytes!(concat!(env!("G2PSIM_DIR"), "/TEXT.TXT"));
static mut SCRATCH: [u8; 64 << 10] = [0; 64 << 10];

#[no_mangle]
fn main() -> ! {
    let mut w = W;
    let heap = g2p::init(&G2P.0, unsafe { &mut *core::ptr::addr_of_mut!(SCRATCH) });
    writeln!(w, "g2psim: heap {heap} B").ok();
    let mut tok = [0u16; 256];
    for (i, line) in TEXT.split(|&b| b == b'\n').filter(|l| !l.is_empty()).enumerate() {
        match g2p::tokens(line, &mut tok) {
            Some((n, ipa)) => {
                write!(w, "L {i}\t{}\t", core::str::from_utf8(ipa).unwrap_or("?")).ok();
                for t in &tok[..n] {
                    write!(w, "{t:02x}").ok();
                }
                writeln!(w).ok();
            }
            None => {
                writeln!(w, "L {i}\tLONG").ok();
            }
        }
    }
    writeln!(w, "stack used {} B, guard intact {}", k210_rt::stack_used(0), k210_rt::stack_guard_intact(0)).ok();
    writeln!(w, "g2psim done").ok();
    exit(0)
}

#[no_mangle]
fn trap_handler(mcause: usize, mepc: usize, mtval: usize) -> ! {
    writeln!(W, "TRAP mcause {mcause:#x} mepc {mepc:#x} mtval {mtval:#x}").ok();
    exit(2)
}

#[panic_handler]
fn panic(info: &core::panic::PanicInfo) -> ! {
    writeln!(W, "PANIC {info}").ok();
    exit(1)
}
