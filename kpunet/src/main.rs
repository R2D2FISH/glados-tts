//! M5 step 2: a chain of KPU layers passing their maps through AI SRAM, bit-exact against
//! glados-tts/tools/k210/kpu.py's simulator. net.bin from `python -m tools.k210.kpu chaintest` (random
//! F0Net-shaped net) or tools/student/k210_f0net.py: one blob shared by all layers; cases of (height,
//! input map, golden compact output), each run at its own height (kpu::with_height), layer by layer
//! (output read back from AI SRAM) and as FIFO bursts with the last layer streamed out by DMA.
#![no_std]
#![no_main]

use embedded_sdmmc::VolumeIdx;
use k210::{kpu, println, sysctl};
use k210_rt as _;

static NET: &[u8] = include_bytes!("../net.bin");
/// Compiled net on the SD card (pushed with glados-tts tools/k210/sdsync.py); used instead of the
/// built-in copy when present.
const SD_DIR: &str = "MODELS";
const SD_NET: &str = "F0DEAD.KPN";
const NETBUF_MAX: usize = 2 << 20;
static mut NETBUF: [u8; NETBUF_MAX] = [0; NETBUF_MAX];

fn load_sd() -> Option<&'static [u8]> {
    let (vm, _) = dock::sd().ok()?;
    let vol = vm.open_volume(VolumeIdx(0)).ok()?;
    let root = vol.open_root_dir().ok()?;
    let dir = root.open_dir(SD_DIR).ok()?;
    let e = dir.find_directory_entry(SD_NET).ok()?;
    let buf = unsafe { &mut *core::ptr::addr_of_mut!(NETBUF) };
    let n = (e.size as usize).min(NETBUF_MAX);
    // no FastReader::tune here: its ~0.14 s costs more than it saves on one 631 KB read
    let mut r = dock::sd::FastReader::new(&vm).ok()?;
    let got = r.read(&e, 0, &mut buf[..n]).ok()?; // CMD18 per contiguous cluster run
    Some(&buf[..got])
}

const BLOB_MAX: usize = 1536 * 1024;
#[repr(C, align(256))]
struct Blob([u8; BLOB_MAX]);
static mut BLOB: Blob = Blob([0; BLOB_MAX]);
const MAX_LAYERS: usize = 64;
const OUT_MAX: usize = 1024 * 1024;
#[repr(C, align(64))]
struct Out([u8; OUT_MAX]);
static mut OUT: Out = Out([0; OUT_MAX]);

fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    let hz = kpu::init();
    k210::dmac::init();
    let c0 = k210::cycles();
    let net = match load_sd() {
        Some(n) => {
            let ms = (k210::cycles() - c0) * 1000 / sysctl::cpu_hz() as u64;
            println!("\nkpunet: net from SD /{SD_DIR}/{SD_NET}: {} bytes in {ms} ms", n.len());
            n
        }
        None => {
            println!("\nkpunet: no /{SD_DIR}/{SD_NET} on the SD card, using the built-in net.bin");
            NET
        }
    };
    assert_eq!(&net[..4], b"KPN2");
    let f = |i: usize| u32_at(net, 4 + 4 * i);
    let (n_layers, n_cases, blob_len, src, dst, c_in, c_out, h_max, wid) = (f(0), f(1), f(2), f(3), f(4), f(5), f(6), f(7), f(8));
    println!("kpunet: KPU {hz} Hz, {n_layers} layers, blob {blob_len} B, {c_in} -> {c_out} ch, compiled {h_max} x {wid}, {n_cases} cases");
    assert!(n_layers <= MAX_LAYERS && blob_len <= BLOB_MAX);
    let mut layers = [[0u64; 12]; MAX_LAYERS];
    let mut p = 40;
    for l in layers[..n_layers].iter_mut() {
        for w in l.iter_mut() {
            *w = u64::from_le_bytes(net[p..p + 8].try_into().unwrap());
            p += 8;
        }
    }
    let bp = k210::dmac::uncached(unsafe { core::ptr::addr_of_mut!(BLOB.0) } as *mut u8);
    for (i, &b) in net[p..p + blob_len].iter().enumerate() {
        unsafe { bp.add(i).write_volatile(b) };
    }
    let blob = kpu::bus_addr(bp);
    p = (p + blob_len + 7) & !7;
    let ob = k210::dmac::uncached(unsafe { core::ptr::addr_of_mut!(OUT.0) } as *mut u8);
    let us = |c: u64| c * 1_000_000 / sysctl::cpu_hz() as u64;
    let mut passed = 0;
    for _ in 0..n_cases {
        let name = core::str::from_utf8(&net[p..p + 44]).unwrap_or("?").trim_end_matches('\0');
        let h = u32_at(net, p + 44);
        let (in_b, out_bytes) = (kpu::map_lines(c_in, h, wid) * 64, c_out * h * wid);
        let input = &net[p + 48..][..in_b];
        let gold = &net[p + 48 + in_b..][..out_bytes];
        p += 48 + in_b + ((out_bytes + 7) & !7);
        assert!(out_bytes <= OUT_MAX);
        let mut lh = [[0u64; 12]; MAX_LAYERS];
        for (d, l) in lh.iter_mut().zip(layers[..n_layers].iter()) {
            *d = kpu::with_height(l, h);
        }
        let lh = &lh[..n_layers];
        let load = || {
            for i in 0..kpu::map_lines(c_out, h, wid) * 64 {
                unsafe { kpu::line_ptr(dst).add(i).write_volatile(0xA5) };
            }
            for (i, &b) in input.iter().enumerate() {
                unsafe { kpu::line_ptr(src).add(i).write_volatile(b) };
            }
            for i in 0..out_bytes {
                unsafe { ob.add(i).write_volatile(0xA5) };
            }
        };
        // layer by layer, output read back from the AI SRAM map
        load();
        let t = kpu::run_chain(lh, blob, 1_000_000).map(us).unwrap_or(u64::MAX);
        let base = kpu::line_ptr(dst);
        let m = (0..out_bytes)
            .filter(|&i| {
                let (c, y, x) = (i / (h * wid), i / wid % h, i % wid);
                (unsafe { base.add(kpu::offset(c, y, x, h, wid)).read_volatile() }) != gold[i]
            })
            .count();
        println!("{name}: per layer {t} us, mismatches {m}");
        let mut ok = m == 0;
        // FIFO bursts, last layer streamed out by DMA
        let mut res = [(0u64, 0usize); 3];
        for r in res.iter_mut() {
            load();
            let t = kpu::run_chain_dma(lh, blob, 4, ob, out_bytes, 1_000_000).map(us).unwrap_or(u64::MAX);
            *r = (t, (0..out_bytes).filter(|&i| unsafe { ob.add(i).read_volatile() } != gold[i]).count());
        }
        println!("{name}: bursts, DMA out (us, mismatches) {res:?}");
        ok &= res.iter().all(|r| r.1 == 0);
        let mut shown = 0;
        for i in 0..out_bytes {
            let got = unsafe { ob.add(i).read_volatile() };
            if got != gold[i] && shown < 8 {
                println!("  MISMATCH {i} got {got} expected {}", gold[i]);
                shown += 1;
            }
        }
        passed += ok as usize;
    }
    println!("kpunet {passed}/{n_cases} bit-exact");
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
