//! M5 step 1: bit-exactness of the KPU against glados-tts/tools/k210/kpu.py's simulator.
//! cases.bin (from `python -m tools.k210.kpu selftest`): per case a layer, its blob, the input map
//! image, the golden output image and a valid-byte mask; every valid output byte must match.
#![no_std]
#![no_main]

use k210::{kpu, println, sysctl};
use k210_rt as _;

static CASES: &[u8] = include_bytes!("../cases.bin");

#[repr(C, align(256))]
struct Blob([u8; 65536]);
static mut BLOB: Blob = Blob([0; 65536]);

fn u32_at(b: &[u8], o: usize) -> u32 {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap())
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    let hz = kpu::init();
    println!("\nkputest: KPU clock (PLL1) {hz} Hz");
    assert_eq!(&CASES[..4], b"KPT1");
    let n = u32_at(CASES, 4) as usize;
    println!("after init: raw/status/mask {:?}", kpu::irq_regs());
    println!("\nkputest: {n} cases");
    let mut off = 8;
    let mut passed = 0;
    for _ in 0..n {
        let name = core::str::from_utf8(&CASES[off..off + 48]).unwrap_or("?").trim_end_matches('\0');
        let h = off + 48;
        let (src, in_lines, dst, out_lines, blob_len) =
            (u32_at(CASES, h) as usize, u32_at(CASES, h + 4) as usize, u32_at(CASES, h + 8) as usize, u32_at(CASES, h + 12) as usize, u32_at(CASES, h + 16) as usize);
        let mut p = h + 24;
        let mut words = [0u64; 12];
        for w in words.iter_mut() {
            *w = u64::from_le_bytes(CASES[p..p + 8].try_into().unwrap());
            p += 8;
        }
        let blob = &CASES[p..p + blob_len];
        p += blob_len;
        let input = &CASES[p..p + in_lines * 64];
        p += in_lines * 64;
        let gold = &CASES[p..p + out_lines * 64];
        p += out_lines * 64;
        let mask = &CASES[p..p + out_lines * 64];
        p += out_lines * 64;
        off = p;
        let bp = k210::dmac::uncached(unsafe { core::ptr::addr_of_mut!(BLOB.0) } as *mut u8);
        for (i, &b) in blob.iter().enumerate() {
            unsafe { bp.add(i).write_volatile(b) };
        }
        let mut counts = [0usize; 5];
        let mut us = 0;
        for c in counts.iter_mut() {
            for (i, &b) in input.iter().enumerate() {
                unsafe { kpu::line_ptr(src).add(i).write_volatile(b) };
            }
            for i in 0..out_lines * 64 {
                unsafe { kpu::line_ptr(dst).add(i).write_volatile(0xA5) };
            }
            let res = kpu::run_layer(&words, kpu::bus_addr(bp), 100_000);
            us = res.map(|c| c * 1_000_000 / sysctl::cpu_hz() as u64).unwrap_or(u64::MAX);
            *c = (0..out_lines * 64).filter(|&i| mask[i] != 0 && unsafe { kpu::line_ptr(dst).add(i).read_volatile() } != gold[i]).count();
        }
        println!("{name}: {us} us, mismatches per run {counts:?}");
        if counts[4] > 0 {
            let mut shown = 0;
            for i in 0..out_lines * 64 {
                let got = unsafe { kpu::line_ptr(dst).add(i).read_volatile() };
                if mask[i] != 0 && got != gold[i] && shown < 6 {
                    println!("  byte {i}: got {got} expected {}", gold[i]);
                    shown += 1;
                }
            }
            let untouched = (0..out_lines * 64).filter(|&i| mask[i] != 0 && unsafe { kpu::line_ptr(dst).add(i).read_volatile() } == 0xA5).count();
            println!("  valid bytes still 0xA5: {untouched}");
        }
        if counts.iter().all(|&c| c == 0) {
            passed += 1;
        }
    }
    println!("kputest {passed}/{n} bit-exact");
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
