//! M5 step 2: a chain of KPU layers passing their maps through AI SRAM, bit-exact against
//! glados-tts/tools/k210/kpu.py's simulator. net.bin from `python -m tools.k210.kpu chaintest` (random
//! F0Net-shaped net) or the F0Net export: one blob shared by all layers, cases of (input map, golden
//! output map). Each case runs layer by layer (wait after each) and as FIFO bursts with
//! the last layer streamed out by DMA.
#![no_std]
#![no_main]

use k210::{kpu, println, sysctl};
use k210_rt as _;

static NET: &[u8] = include_bytes!("../net.bin");

const BLOB_MAX: usize = 512 * 1024;
#[repr(C, align(256))]
struct Blob([u8; BLOB_MAX]);
static mut BLOB: Blob = Blob([0; BLOB_MAX]);
const MAX_LAYERS: usize = 64;
const OUT_MAX: usize = 256 * 1024;
#[repr(C, align(64))]
struct Out([u8; OUT_MAX]);
static mut OUT: Out = Out([0; OUT_MAX]);

fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}

fn mismatches(dst: usize, gold: &[u8], mask: &[u8]) -> usize {
    (0..gold.len()).filter(|&i| mask[i] != 0 && unsafe { kpu::line_ptr(dst).add(i).read_volatile() } != gold[i]).count()
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    let hz = kpu::init();
    assert_eq!(&NET[..4], b"KPN1");
    let (n_layers, n_cases, blob_len, src, dst, in_lines, out_lines, out_bytes) =
        (u32_at(NET, 4), u32_at(NET, 8), u32_at(NET, 12), u32_at(NET, 16), u32_at(NET, 20), u32_at(NET, 24), u32_at(NET, 28), u32_at(NET, 32));
    k210::dmac::init();
    println!("\nkpunet: KPU {hz} Hz, {n_layers} layers, blob {blob_len} B, maps in {in_lines} / out {out_lines} lines, {n_cases} cases");
    assert!(n_layers <= MAX_LAYERS && blob_len <= BLOB_MAX);
    let mut layers = [[0u64; 12]; MAX_LAYERS];
    let mut p = 40;
    for l in layers[..n_layers].iter_mut() {
        for w in l.iter_mut() {
            *w = u64::from_le_bytes(NET[p..p + 8].try_into().unwrap());
            p += 8;
        }
    }
    let layers = &layers[..n_layers];
    let bp = k210::dmac::uncached(unsafe { core::ptr::addr_of_mut!(BLOB.0) } as *mut u8);
    for (i, &b) in NET[p..p + blob_len].iter().enumerate() {
        unsafe { bp.add(i).write_volatile(b) };
    }
    let blob = kpu::bus_addr(bp);
    p = (p + blob_len + 7) & !7;
    let (in_b, out_b, out_c) = (in_lines * 64, out_lines * 64, (out_bytes + 7) & !7);
    let mask = &NET[p + n_cases * (48 + in_b + out_b + out_c)..][..out_b];
    let ob = k210::dmac::uncached(unsafe { core::ptr::addr_of_mut!(OUT.0) } as *mut u8);
    assert!(out_c <= OUT_MAX);
    let us = |c: u64| c * 1_000_000 / sysctl::cpu_hz() as u64;
    let mut passed = 0;
    for _ in 0..n_cases {
        let name = core::str::from_utf8(&NET[p..p + 48]).unwrap_or("?").trim_end_matches('\0');
        let input = &NET[p + 48..][..in_b];
        let gold = &NET[p + 48 + in_b..][..out_b];
        let gold_c = &NET[p + 48 + in_b + out_b..][..out_bytes];
        p += 48 + in_b + out_b + out_c;
        let load = || {
            for i in 0..out_b {
                unsafe { kpu::line_ptr(dst).add(i).write_volatile(0xA5) };
            }
            for (i, &b) in input.iter().enumerate() {
                unsafe { kpu::line_ptr(src).add(i).write_volatile(b) };
            }
            for i in 0..out_c {
                unsafe { ob.add(i).write_volatile(0xA5) };
            }
        };
        let mut ok = true;
        // layer by layer
        load();
        let mut t = 0;
        for l in layers {
            t += kpu::run_layer(l, blob, 100_000).map(us).unwrap_or(u64::MAX / 64);
        }
        let m = mismatches(dst, gold, mask);
        println!("{name}: per layer {t} us, mismatches {m}");
        ok &= m == 0;
        let mut res = [(0u64, 0usize); 3];
        // FIFO bursts, last layer streamed out by DMA
        for r in res.iter_mut() {
            load();
            let t = kpu::run_chain_dma(layers, blob, 4, ob, out_bytes, 1_000_000).map(us).unwrap_or(u64::MAX);
            *r = (t, (0..out_bytes).filter(|&i| unsafe { ob.add(i).read_volatile() } != gold_c[i]).count());
        }
        println!("{name}: bursts, DMA out (us, mismatches) {res:?}");
        if res[0].1 != 0 {
            let b: [u8; 8] = core::array::from_fn(|i| unsafe { ob.add(i).read_volatile() });
            println!("  stream head {b:?} expected {:?}", &gold_c[..8]);
        }
        ok &= res.iter().all(|r| r.1 == 0);
        if !ok {
            let mut shown = 0;
            for i in 0..out_b {
                let got = unsafe { kpu::line_ptr(dst).add(i).read_volatile() };
                if mask[i] != 0 && got != gold[i] && shown < 6 {
                    println!("  byte {i}: got {got} expected {}", gold[i]);
                    shown += 1;
                }
            }
        }
        passed += ok as usize;
    }
    println!("kpunet {passed}/{n_cases} bit-exact");
    loop {}
}

#[no_mangle]
fn trap_handler(mcause: usize, mepc: usize, mtval: usize) -> ! {
    println!("TRAP mcause {mcause:#x} mepc {mepc:#x} mtval {mtval:#x}");
    loop {}
}

#[panic_handler]
fn panic(info: &core::panic::PanicInfo) -> ! {
    println!("PANIC {info}");
    loop {}
}
