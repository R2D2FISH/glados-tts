//! Interrupt infrastructure check: gapless mic streaming with DMA ping-pong driven by the DMA
//! block-done interrupt, while the main loop is busy in 40 ms stretches (like SD writes).
#![no_std]
#![no_main]

use core::sync::atomic::{AtomicU32, Ordering};
use k210::{dmac, fpioa, i2s, irq, println, sysctl, Function};
use k210_rt as _;

const CH: u8 = 1;
const FRAMES: usize = 512; // per block: 32 ms at 16 kHz
const WORDS: usize = FRAMES * 2;
const BLOCKS: u32 = 64;

static mut BUF: [[u32; WORDS]; 2] = [[0; WORDS]; 2];
static DONE: AtomicU32 = AtomicU32::new(0);
static FIRST_OVR: AtomicU32 = AtomicU32::new(u32::MAX);
static mut LAT: [u32; BLOCKS as usize] = [0; BLOCKS as usize];

fn buf(i: usize) -> *mut u32 {
    dmac::uncached(unsafe { core::ptr::addr_of_mut!(BUF[i]) } as *mut u32)
}

fn on_dma() {
    let c0 = k210::cycles();
    dmac::clear_irq(CH);
    let n = DONE.fetch_add(1, Ordering::SeqCst) + 1;
    if n < BLOCKS {
        i2s::rx_dma(i2s::Dev::I2s0, CH, buf(n as usize % 2), WORDS);
    }
    unsafe { LAT[n as usize - 1] = (k210::cycles() - c0) as u32 };
    if i2s::rx_overrun(i2s::Dev::I2s0, 0) {
        let _ = FIRST_OVR.compare_exchange(u32::MAX, n, Ordering::SeqCst, Ordering::SeqCst);
    }
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    sysctl::pll2_audio();
    fpioa::set_function(dock::pins::MIC_DATA, Function::I2S0_IN_D0);
    fpioa::set_function(dock::pins::MIC_WS, Function::I2S0_WS);
    fpioa::set_function(dock::pins::MIC_BCK, Function::I2S0_SCLK);
    i2s::init(i2s::Dev::I2s0);
    let rate = i2s::set_rate(i2s::Dev::I2s0, 16_000);
    irq::init();
    irq::register(irq::source::DMA0 + CH as usize, 1, on_dma);
    dmac::enable_block_irq(CH);
    i2s::rx_enable(i2s::Dev::I2s0, 0);
    let _ = i2s::rx_overrun(i2s::Dev::I2s0, 0);
    let c0 = k210::cycles();
    i2s::rx_dma(i2s::Dev::I2s0, CH, buf(0), WORDS);
    let mut busy = 0u32;
    while DONE.load(Ordering::SeqCst) < BLOCKS {
        k210::delay_us(40_000); // the main loop is "busy writing to SD"
        busy += 1;
    }
    let t = (k210::cycles() - c0) as f64 / sysctl::cpu_hz() as f64;
    let expect = BLOCKS as f64 * FRAMES as f64 / rate as f64;
    // only overruns while streaming count: after the last block the receiver keeps filling its FIFO
    let overrun = FIRST_OVR.load(Ordering::SeqCst) != u32::MAX;
    let lat = unsafe { &*core::ptr::addr_of!(LAT) };
    println!("first overrun seen after block {}, restart cost max {} cycles ({:.1} us)", FIRST_OVR.load(Ordering::SeqCst) as i64,
             lat.iter().max().unwrap(), *lat.iter().max().unwrap() as f32 / 390.0);
    println!("\nirqtest: {} blocks by interrupt in {:.3} s (audio {:.3} s), main loop busy {} x 40 ms, overrun {}",
             DONE.load(Ordering::SeqCst), t, expect, busy, overrun);
    println!("irqtest {}", if !overrun && (t - expect).abs() < 0.05 { "PASS" } else { "FAIL" });
    k210::idle()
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
