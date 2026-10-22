//! Start-up as the SM64 port does it (sm64-k210 notes/firmware-requests.md, item 13: some boots hang
//! after `set_cpu_hz`, in `kpu::init`): a 3.7 MB image, console, CPU clock, KPU / AI SRAM clock, LCD,
//! AI SRAM zeroed, hart 1 started. One character per step goes straight into the UART FIFO, so the
//! last one printed shows where a hang is. (It was the PLL1 lock wait in `kpu::init`, waiting for
//! both lock bits: 4 of 8 boots stopped at `2`.)
#![no_std]
#![no_main]

use core::sync::atomic::{AtomicU32, Ordering};
use k210::{println, sysctl, uarths};
use k210_rt as _;

/// Image padding (loaded, nonzero) so the image is as big as the game's.
#[used]
static PAD: [u64; 3_700_000 / 8] = {
    let mut a = [0u64; 3_700_000 / 8];
    let mut i = 0;
    while i < a.len() {
        a[i] = (i as u64).wrapping_mul(0x9e37_79b9_7f4a_7c15);
        i += 1;
    }
    a
};

fn mark(c: u8) {
    uarths::putc(c);
}

static H1: AtomicU32 = AtomicU32::new(0);

fn hart1() -> ! {
    H1.store(1, Ordering::Release);
    k210::idle()
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    mark(b'0');
    sysctl::set_cpu_hz(390_000_000);
    mark(b'1');
    sysctl::on_cpu_change(|_| {});
    mark(b'2');
    k210::kpu::init();
    mark(b'3');
    let lcd = dock::lcd::Lcd::new(dock::lcd::MADCTL_DOCK);
    mark(b'4');
    lcd.flush();
    mark(b'5');
    let ai = k210::kpu::AI_RAM as *mut u64;
    for i in 0..(2 << 20) / 8 {
        unsafe { ai.add(i).write_volatile(0) };
    }
    mark(b'6');
    k210_rt::start_hart1(hart1);
    let t0 = k210::cycles();
    while H1.load(Ordering::Acquire) == 0 && k210::cycles() - t0 < 390_000_000 {}
    let pad = unsafe { core::ptr::read_volatile(&PAD[PAD.len() - 1]) };
    println!("\nboottest: {} (pad ok {})", if H1.load(Ordering::Acquire) != 0 { "OK" } else { "hart 1 SILENT" },
             pad == ((PAD.len() - 1) as u64).wrapping_mul(0x9e37_79b9_7f4a_7c15));
    k210::idle()
}

#[no_mangle]
fn trap_handler(mcause: usize, mepc: usize, mtval: usize) -> ! {
    k210::eprintln!("TRAP hart {} mcause {mcause:#x} mepc {mepc:#x} mtval {mtval:#x}", k210_rt::hart_id());
    k210::idle()
}

#[panic_handler]
fn panic(info: &core::panic::PanicInfo) -> ! {
    k210::eprintln!("PANIC {info}");
    k210::idle()
}
