//! Dual-hart scheduler test (k210-sched). Board: ISP-load like any image. QEMU:
//!     cargo build --release -p dualtest --features qemu
//!     qemu-system-riscv64 -machine virt -smp 2 -m 64M -bios none -nographic \
//!         -kernel target/riscv64gc-unknown-none-elf/release/dualtest
//! Checks: hart 1 starts and runs its own executor; a SpinMutex shared by both harts; channel
//! ping-pong across harts (round-trip time); bulk data through ordinary cached memory handed over by
//! a channel (cache coherence between the harts); timers and a Ticker on both harts.
#![no_std]
#![no_main]

use core::sync::atomic::{AtomicU32, AtomicU64, Ordering};
use k210 as _; // k210_external_irq (PLIC dispatch)
use k210_rt as _;
use k210_sched::sync::{Channel, Signal, SpinMutex};
use k210_sched::time::{self, Ticker};
use k210_sched::{hart_id, run, spawn};

// ---------------------------------------------------------------- console

#[cfg(feature = "qemu")]
mod con {
    pub struct W;
    impl core::fmt::Write for W {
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
    pub fn init() {}
    pub fn cpu_hz() -> u64 {
        1_000_000_000 // QEMU's mcycle is instruction-count based; only ratios mean anything
    }
    pub fn mtime_hz() -> u64 {
        10_000_000
    }
}

#[cfg(not(feature = "qemu"))]
mod con {
    pub struct W;
    impl core::fmt::Write for W {
        fn write_str(&mut self, s: &str) -> core::fmt::Result {
            core::fmt::Write::write_str(&mut k210::uarths::Writer, s)
        }
    }
    pub fn init() {
        dock::console(115_200);
    }
    pub fn cpu_hz() -> u64 {
        k210::sysctl::cpu_hz() as u64
    }
    pub fn mtime_hz() -> u64 {
        cpu_hz() / 50
    }
}

static PRINT: SpinMutex<()> = SpinMutex::new(());

macro_rules! say {
    ($($t:tt)*) => {{
        use core::fmt::Write;
        PRINT.lock(|_| { let _ = writeln!(con::W, $($t)*); });
    }};
}

fn cycles() -> u64 {
    let c: u64;
    unsafe { core::arch::asm!("csrr {0}, mcycle", out(reg) c) };
    c
}

// ---------------------------------------------------------------- shared state

static HART1_ALIVE: AtomicU32 = AtomicU32::new(0);
static COUNTER: SpinMutex<u64> = SpinMutex::new(0);
const INCS: u64 = 100_000;
static INC_DONE: Channel<usize, 2> = Channel::new();

static PING: Channel<u32, 4> = Channel::new();
static PONG: Channel<u32, 4> = Channel::new();
const ROUNDS: u32 = 10_000;

const BUF_WORDS: usize = 64 * 1024; // 512 KiB, well past both L1 caches
static mut BULK: [u64; BUF_WORDS] = [0; BUF_WORDS];
static BULK_READY: Channel<u64, 1> = Channel::new(); // carries the pattern seed
static BULK_CHECKED: Signal<usize> = Signal::new(); // mismatch count

static H1_TICKS: AtomicU64 = AtomicU64::new(0);
static DONE: Signal<()> = Signal::new();

// ---------------------------------------------------------------- hart 1

fn hart1() -> ! {
    HART1_ALIVE.store(0x600D, Ordering::Release);
    spawn(async {
        for _ in 0..INCS {
            COUNTER.lock(|c| *c += 1);
        }
        INC_DONE.send(1).await;
    });
    spawn(async {
        loop {
            let v = PING.recv().await;
            PONG.send(v + 1).await;
        }
    });
    spawn(async {
        // fill the bulk buffer with plain stores, then hand it over
        let seed = 0x9e37_79b9_7f4a_7c15u64;
        let b = unsafe { &mut *core::ptr::addr_of_mut!(BULK) };
        for (i, w) in b.iter_mut().enumerate() {
            *w = seed ^ (i as u64).wrapping_mul(0x2545_f491_4f6c_dd1d);
        }
        BULK_READY.send(seed).await;
    });
    spawn(async {
        let mut t = Ticker::every_us(1000);
        loop {
            t.next().await;
            H1_TICKS.fetch_add(1, Ordering::Relaxed);
        }
    });
    run()
}

// ---------------------------------------------------------------- hart 0

async fn tests() {
    let hz = con::cpu_hz();
    // 1. hart 1 alive
    let t0 = time::now();
    while HART1_ALIVE.load(Ordering::Acquire) != 0x600D {
        if time::now() - t0 > time::us_to_ticks(200_000) {
            say!("FAIL hart 1 did not start within 200 ms");
            return;
        }
        k210_sched::yield_now().await;
    }
    say!("ok   hart 1 started after {} us", time::ticks_to_us(time::now() - t0));

    // 2. shared mutex from both harts
    for _ in 0..INCS {
        COUNTER.lock(|c| *c += 1);
    }
    INC_DONE.recv().await;
    let c = COUNTER.lock(|c| *c);
    say!("{:<4} mutex counter {} (expect {})", if c == 2 * INCS { "ok" } else { "FAIL" }, c, 2 * INCS);

    // 3. ping-pong round trips
    let c0 = cycles();
    let m0 = time::now();
    let mut bad = 0;
    for i in 0..ROUNDS {
        PING.send(i).await;
        if PONG.recv().await != i + 1 {
            bad += 1;
        }
    }
    let (dc, dm) = (cycles() - c0, time::now() - m0);
    say!("{:<4} ping-pong {} rounds, {} wrong, {:.2} us / round trip ({} cycles)",
         if bad == 0 { "ok" } else { "FAIL" }, ROUNDS, bad,
         time::ticks_to_us(dm) as f64 / ROUNDS as f64, dc / ROUNDS as u64);

    // 4. bulk data written by hart 1 with plain stores, read here
    let seed = BULK_READY.recv().await;
    let b = unsafe { &*core::ptr::addr_of!(BULK) };
    let wrong = b.iter().enumerate().filter(|(i, w)| **w != seed ^ (*i as u64).wrapping_mul(0x2545_f491_4f6c_dd1d)).count();
    BULK_CHECKED.signal(wrong);
    say!("{:<4} bulk {} KiB via cached memory, {} words wrong", if wrong == 0 { "ok" } else { "FAIL" }, BUF_WORDS * 8 / 1024, wrong);

    // 5. timers: 10 x 10 ms here, while hart 1 ticks at 1 kHz
    let ticks0 = H1_TICKS.load(Ordering::Relaxed);
    let m0 = time::now();
    for _ in 0..10 {
        time::sleep_us(10_000).await;
    }
    let el = time::ticks_to_us(time::now() - m0);
    let ticks = H1_TICKS.load(Ordering::Relaxed) - ticks0;
    say!("{:<4} sleep 10 x 10 ms took {} us; hart 1 ticker counted {} (expect ~100)",
         if (100_000..=101_000).contains(&el) && (95..=105).contains(&ticks) { "ok" } else { "FAIL" }, el, ticks);
    let _ = hz;
    DONE.signal(());
}

#[no_mangle]
fn main() -> ! {
    con::init();
    time::init(con::mtime_hz());
    say!("\ndualtest: hart {} up, mtime {} Hz", hart_id(), con::mtime_hz());
    k210_sched::start_hart1(hart1);
    spawn(tests());
    spawn(async {
        DONE.wait().await;
        say!("dualtest done");
    });
    run()
}

#[no_mangle]
fn trap_handler(mcause: usize, mepc: usize, mtval: usize) -> ! {
    say!("TRAP hart {} mcause {mcause:#x} mepc {mepc:#x} mtval {mtval:#x}", hart_id());
    loop {
        unsafe { core::arch::asm!("wfi") };
    }
}

#[panic_handler]
fn panic(info: &core::panic::PanicInfo) -> ! {
    say!("PANIC hart {} {info}", hart_id());
    loop {
        unsafe { core::arch::asm!("wfi") };
    }
}
