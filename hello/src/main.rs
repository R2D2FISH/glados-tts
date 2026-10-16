//! M1: prove the toolchain, startup and console. Prints the clock tree, blinks the RGB LED, echoes input.
#![no_std]
#![no_main]

use k210::{fpioa, gpiohs, println, sysctl, uarths, Function};

const LEDS: [(usize, Function, u8); 3] = [(14, Function::GPIOHS0, 0), (13, Function::GPIOHS1, 1), (12, Function::GPIOHS2, 2)];

#[no_mangle]
fn main() -> ! {
    fpioa::init();
    fpioa::set_function(4, Function::UARTHS_RX);
    fpioa::set_function(5, Function::UARTHS_TX);
    uarths::init(115_200);
    let (misa, hart): (usize, usize);
    unsafe {
        core::arch::asm!("csrr {0}, misa", out(reg) misa);
        core::arch::asm!("csrr {0}, mhartid", out(reg) hart);
    }
    println!("\nglados-k210 hello: hart {hart}, misa {misa:#x}");
    println!("pll0 {} Hz, cpu {} Hz, uarths {} baud", sysctl::pll0_hz(), sysctl::cpu_hz(), uarths::baud());
    println!("heap from {:#x}", k210_rt::heap_start());
    for (pin, f, ch) in LEDS {
        fpioa::set_function(pin, f);
        gpiohs::set_output(ch);
        gpiohs::write(ch, true); // active low: off
    }
    let mut n = 0u32;
    let mut last = k210::cycles();
    loop {
        if let Some(b) = uarths::getc() {
            println!("echo {:#04x} '{}'", b, b as char);
        }
        if k210::cycles() - last > sysctl::cpu_hz() as u64 / 2 {
            last = k210::cycles();
            let ch = (n % 3) as u8;
            for (_, _, c) in LEDS {
                gpiohs::write(c, c != ch);
            }
            println!("tick {n} (fp check: {:.3})", libm_free_sqrt(n as f32 + 2.0));
            n += 1;
        }
    }
}

/// Exercise the FPU without libm: f32 sqrt via the hardware instruction.
fn libm_free_sqrt(x: f32) -> f32 {
    let r: f32;
    unsafe { core::arch::asm!("fsqrt.s {0}, {1}", out(freg) r, in(freg) x) };
    r
}

#[no_mangle]
fn trap_handler(mcause: usize, mepc: usize, mtval: usize) -> ! {
    println!("TRAP mcause {mcause:#x} mepc {mepc:#x} mtval {mtval:#x}");
    k210::idle()
}

#[panic_handler]
fn panic(info: &core::panic::PanicInfo) -> ! {
    println!("PANIC {info}");
    k210::idle()
}
