//! boot2: tiny RAM-resident loader. Announces itself at 115200, then serves k210-link.
#![no_std]
#![no_main]

use k210::{fpioa, uarths, Function};
use k210_rt as _; // link the startup code

#[no_mangle]
fn main() -> ! {
    fpioa::init();
    fpioa::set_function(4, Function::UARTHS_RX);
    fpioa::set_function(5, Function::UARTHS_TX);
    uarths::init(115_200);
    k210_link::crc_init();
    k210_link::set_uncached(true); // the image goes straight to SRAM, where instruction fetch reads it
    uarths::write(b"\r\nboot2 ready\r\n");
    let (mut i, mut o) = ([0u8; 0], [0u8; 0]);
    k210_link::serve(&mut i, &mut o, &mut k210_link::NoCommands)
}

#[no_mangle]
fn trap_handler(mcause: usize, mepc: usize, _mtval: usize) -> ! {
    k210::println!("boot2 TRAP {mcause:#x} at {mepc:#x}");
    k210::idle()
}

#[panic_handler]
fn panic(_: &core::panic::PanicInfo) -> ! {
    uarths::write(b"boot2 panic\r\n");
    k210::idle()
}
