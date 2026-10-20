//! CPU clock control (k210::sysctl::set_cpu_hz) and how far this board overclocks. Steps the CPU
//! from 200 to 637 MHz; at each step both harts run a memory + integer + FPU workload whose hash
//! must match the stock-clock reference. The console staying readable checks the real clock against
//! the PLL arithmetic (UARTHS divides the CPU clock: a few % off garbles 115200 baud). Stops at the
//! first wrong hash, drops back to stock, then soaks the fastest clean step for 10 s.
#![no_std]
#![no_main]

use core::sync::atomic::{AtomicU32, AtomicU64, Ordering};
use k210::{println, sysctl};
use k210_rt as _;

/// 650 MHz traps on this Dock (illegal instruction in the first hot loop after the switch, the same
/// pc every time: fetch timing fails), 637 MHz is the last clean 13 MHz step.
const STEPS: [u32; 10] = [200, 300, 390, 455, 507, 559, 598, 611, 624, 637];

const WORDS: usize = 128 * 1024; // 1 MiB per hart, well past the L1 caches
static mut BUF: [[u64; WORDS]; 2] = [[0; WORDS]; 2];

/// Fill with xorshift, read back mixing, then an FPU chain folded in. Deterministic per seed.
fn work(hart: usize, seed: u64) -> u64 {
    let b = unsafe { &mut (*core::ptr::addr_of_mut!(BUF))[hart] };
    let mut h = 0u64;
    for pass in 0..4u64 {
        let mut x = seed ^ (pass + 1).wrapping_mul(0x9e37_79b9_7f4a_7c15);
        for w in b.iter_mut() {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
            *w = x;
        }
        for (i, &w) in b.iter().enumerate().rev() {
            h = (h ^ w).rotate_left(23).wrapping_mul(0x2545_f491_4f6c_dd1d) ^ i as u64;
        }
    }
    let mut f = (seed & 0xffff) as f64 + 1.5;
    for i in 0..100_000 {
        f = sqrt(f * 1.000_001 + 0.25) + (i & 7) as f64;
    }
    h ^ f.to_bits()
}

fn sqrt(x: f64) -> f64 {
    let r: f64;
    unsafe { core::arch::asm!("fsqrt.d {0}, {1}", out(freg) r, in(freg) x) };
    r
}

// hart 1: run `work` each time GO advances, publish the hash
static GO: AtomicU32 = AtomicU32::new(0);
static H1_DONE: AtomicU32 = AtomicU32::new(0);
static H1_HASH: AtomicU64 = AtomicU64::new(0);
static SEED: AtomicU64 = AtomicU64::new(0);

fn hart1() -> ! {
    let mut seen = 0;
    loop {
        let g = GO.load(Ordering::Acquire);
        if g != seen {
            seen = g;
            H1_HASH.store(work(1, SEED.load(Ordering::Relaxed)), Ordering::Relaxed);
            H1_DONE.store(g, Ordering::Release);
        }
    }
}

/// One round on both harts; returns (hart 0 hash, hart 1 hash, cycles on hart 0).
fn round(seed: u64) -> (u64, u64, u64) {
    SEED.store(seed, Ordering::Relaxed);
    let g = GO.fetch_add(1, Ordering::AcqRel) + 1;
    let c0 = k210::cycles();
    let h0 = work(0, seed);
    let dc = k210::cycles() - c0;
    while H1_DONE.load(Ordering::Acquire) != g {}
    (h0, H1_HASH.load(Ordering::Relaxed), dc)
}

fn reference(seed: u64) -> (u64, u64) {
    let (h0, h1, _) = round(seed);
    (h0, h1)
}

/// Returns the seconds per round, or None if any hash was wrong.
fn step(mhz: u32, rounds: u32, refs: &[(u64, u64); 4]) -> Option<f32> {
    println!("-> {} MHz", mhz);
    let cpu = sysctl::set_cpu_hz(mhz * 1_000_000);
    let (mut bad, mut cyc) = (0, 0);
    for r in 0..rounds {
        let k = (r % 4) as usize;
        let (h0, h1, dc) = round(k as u64 * 77 + 1);
        bad += (h0 != refs[k].0) as u32 + (h1 != refs[k].1) as u32;
        cyc = dc;
    }
    println!("{:<4} cpu {:>3} MHz (pll0 {} MHz), baud {}: {} rounds x 2 harts, {} wrong, round {:.1} ms",
             if bad == 0 { "ok" } else { "FAIL" }, cpu / 1_000_000, sysctl::pll0_hz() / 1_000_000,
             k210::uarths::baud(), rounds, bad, cyc as f32 / cpu as f32 * 1000.0);
    (bad == 0).then_some(cyc as f32 / cpu as f32)
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    let s = unsafe { &*k210::pac::Sysctl::ptr() }.clk_sel0().read();
    println!("\nclocktest: cpu {} MHz, pll0 {} MHz, apb0/1/2 sel {}/{}/{}", sysctl::cpu_hz() / 1_000_000,
             sysctl::pll0_hz() / 1_000_000, s.apb0_clk_sel().bits(), s.apb1_clk_sel().bits(), s.apb2_clk_sel().bits());
    k210_rt::start_hart1(hart1);
    let stock = sysctl::cpu_hz();
    let refs = [reference(1), reference(78), reference(155), reference(232)];
    println!("reference hashes at stock taken");

    let (mut best, mut best_round) = (stock / 1_000_000, 0.05f32);
    for mhz in STEPS {
        match step(mhz, 12, &refs) {
            Some(t) if mhz > best => (best, best_round) = (mhz, t),
            Some(_) => {}
            None => break,
        }
    }
    sysctl::set_cpu_hz(stock);
    println!("back at {} MHz; fastest clean step {} MHz", sysctl::cpu_hz() / 1_000_000, best);
    if best > stock / 1_000_000 {
        println!("soak: {} MHz for ~10 s", best);
        step(best, (10.0 / best_round) as u32, &refs);
        sysctl::set_cpu_hz(stock);
    }
    println!("clocktest done at {} MHz", sysctl::cpu_hz() / 1_000_000);
    k210::idle()
}

#[no_mangle]
fn trap_handler(mcause: usize, mepc: usize, mtval: usize) -> ! {
    println!("TRAP hart {} mcause {mcause:#x} mepc {mepc:#x} mtval {mtval:#x}", k210_rt::hart_id());
    k210::idle()
}

#[panic_handler]
fn panic(info: &core::panic::PanicInfo) -> ! {
    println!("PANIC {info}");
    k210::idle()
}
