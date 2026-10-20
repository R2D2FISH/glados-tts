//! M3: SD card over SPI1 (Dock: CLK 27, MOSI 28, MISO 26, CS 29) with FAT32 via embedded-sdmmc.
//! Prints card info and the root listing, then times a 1 MiB write + read-back in /OUT.
#![no_std]
#![no_main]

use core::ops::ControlFlow;
use embedded_sdmmc::{Mode, SdCard, TimeSource, Timestamp, VolumeIdx, VolumeManager};
use k210::{fpioa, gpiohs, println, spi, sysctl, uarths, Function};
use k210_rt as _;

struct FixedTime;
impl TimeSource for FixedTime {
    fn get_timestamp(&self) -> Timestamp {
        Timestamp::from_calendar(2026, 10, 16, 0, 0, 0).unwrap()
    }
}

const CS: u8 = 7;
static mut BUF: [u8; 32768] = [0; 32768];
const BIG_MAX: usize = 2 << 20;
static mut BIG: [u8; BIG_MAX] = [0; BIG_MAX];
static mut BIG2: [u8; 1 << 20] = [0; 1 << 20];

fn pat(n: usize) -> u8 {
    (n % 32768 * 7 + 3) as u8
}

fn secs(c0: u64) -> f32 {
    (k210::cycles() - c0) as f32 / sysctl::cpu_hz() as f32
}

#[no_mangle]
fn main() -> ! {
    fpioa::init();
    fpioa::set_function(4, Function::UARTHS_RX);
    fpioa::set_function(5, Function::UARTHS_TX);
    uarths::init(115_200);
    println!("\nsdtest: spi1 source {} Hz", spi::source_hz());
    fpioa::set_function(27, Function::SPI1_SCLK);
    fpioa::set_function(28, Function::SPI1_D0);
    fpioa::set_function(26, Function::SPI1_D1);
    fpioa::set_function(29, Function::GPIOHS7);
    spi::init(400_000);
    let dev = spi::Spi1Device::new(CS);
    gpiohs::write(CS, true);
    spi::idle_clocks(10);
    let card = SdCard::new(dev, spi::Delay);
    match card.num_bytes() {
        Ok(n) => println!("card: {:?}, {} MB", card.get_card_type(), n / 1_000_000),
        Err(e) => {
            println!("card init failed: {e:?}");
            k210::idle()
        }
    }
    let hz = spi::set_hz(25_000_000);
    println!("spi now {hz} Hz");
    let vm: VolumeManager<_, _, 4, 4, 1> = VolumeManager::new_with_limits(card, FixedTime, 0);
    let vol = match vm.open_volume(VolumeIdx(0)) {
        Ok(v) => v,
        Err(e) => {
            println!("open volume: {e:?}");
            k210::idle()
        }
    };
    let root = vol.open_root_dir().unwrap();
    println!("root:");
    root.iterate_dir(|e| {
        println!("  {:12} {:>9} {}", e.name, e.size, if e.attributes.is_directory() { "<dir>" } else { "" });
        ControlFlow::Continue(())
    })
    .unwrap();
    let out = root.open_dir("OUT").unwrap();
    let buf = unsafe { &mut *core::ptr::addr_of_mut!(BUF) };
    for (i, b) in buf.iter_mut().enumerate() {
        *b = (i * 7 + 3) as u8;
    }
    let f = out.open_file_in_dir("SPEED.BIN", Mode::ReadWriteCreateOrTruncate).unwrap();
    let c0 = k210::cycles();
    for _ in 0..32 {
        f.write(buf).unwrap();
    }
    f.flush().unwrap();
    let w = secs(c0);
    f.seek_from_start(0).unwrap();
    let c0 = k210::cycles();
    let (mut n, mut ok) = (0usize, true);
    while !f.is_eof() {
        let got = f.read(buf).unwrap();
        ok &= buf[..got].iter().enumerate().all(|(i, &b)| b == ((n + i) % 32768 * 7 + 3) as u8);
        n += got;
    }
    let r = secs(c0);
    f.close().unwrap();
    println!("1 MiB: write {:.2} s ({:.0} KiB/s), read {:.2} s ({:.0} KiB/s), {} bytes, verify {}", w, 1024.0 / w, r, 1024.0 / r, n, ok);

    // multi-block fast path (dock::sd): whole file, unaligned head/tail, past EOF, then the slow
    // path again (card state intact after raw commands) and the model file both ways
    let mut fast = match dock::sd::FastReader::new(&vm) {
        Ok(f) => f,
        Err(e) => {
            println!("FAIL fast reader: {e:?}");
            k210::idle()
        }
    };
    println!("fast reader: {} KiB clusters", fast.cluster_bytes() / 1024);
    let big = unsafe { &mut *core::ptr::addr_of_mut!(BIG) };
    let e = out.find_directory_entry("SPEED.BIN").unwrap();
    let c0 = k210::cycles();
    let got = fast.read(&e, 0, &mut big[..1 << 20]);
    let t = secs(c0);
    let ok = got == Ok(1 << 20) && big[..1 << 20].iter().enumerate().all(|(i, &b)| b == pat(i));
    println!("{:<4} fast 1 MiB: {:.3} s ({:.0} KiB/s) {:?}", if ok { "ok" } else { "FAIL" }, t, 1024.0 / t, got.map(|_| ()));
    for (off, len) in [(1000usize, 300_001usize), (511, 2), (513, 70_000), ((1 << 20) - 100, 1000), ((1 << 20) + 5, 10)] {
        big[..len].fill(0x5a);
        let want = len.min((1usize << 20).saturating_sub(off));
        let got = fast.read(&e, off as u32, &mut big[..len]);
        let ok = got == Ok(want) && big[..want].iter().enumerate().all(|(i, &b)| b == pat(off + i));
        println!("{:<4} fast read at {off} len {len}: {:?} (expect {want})", if ok { "ok" } else { "FAIL" }, got);
    }
    let f = out.open_file_in_dir("SPEED.BIN", Mode::ReadOnly).unwrap();
    let n = f.read(buf).unwrap();
    println!("{:<4} slow read after fast: {} bytes match", if buf[..n].iter().enumerate().all(|(i, &b)| b == pat(i)) { "ok" } else { "FAIL" }, n);
    f.close().unwrap();
    // high-speed mode (CMD6) + SPI <= 50 MHz; sweep the RX sample delay if blocks fail their CRC
    if let Ok(models) = root.open_dir("MODELS") {
        if let Ok(e) = models.find_directory_entry("F0DEAD.KPN") {
            let size = (e.size as usize).min(BIG_MAX);
            let c0 = k210::cycles();
            let got = fast.read(&e, 0, &mut big[..size]);
            let t = secs(c0);
            let f = models.open_file_in_dir("F0DEAD.KPN", Mode::ReadOnly).unwrap();
            let c0 = k210::cycles();
            let (mut n, mut same) = (0usize, true);
            while !f.is_eof() && n < size {
                let k = f.read(buf).unwrap();
                same &= buf[..k] == big[n..n + k];
                n += k;
            }
            let ts = secs(c0);
            f.close().unwrap();
            println!("{:<4} F0DEAD.KPN {} bytes: fast {:.3} s ({:.0} KiB/s), slow {:.3} s ({:.0} KiB/s), identical {} {:?}",
                     if same && got == Ok(size) { "ok" } else { "FAIL" }, size, t, size as f32 / 1024.0 / t, ts,
                     size as f32 / 1024.0 / ts, same, got.map(|_| ()));
            // tuned bus for the fast path, then a soak against the copy above
            match fast.tune(50_000_000) {
                Ok((hz, d, hs)) => println!("tuned: spi {hz} Hz, rx delay {d}, card high-speed mode {hs}; embedded-sdmmc stays at {} Hz",
                                            spi::requested_hz()),
                Err(e) => println!("FAIL tune: {e:?}"),
            }
            let big2 = unsafe { &mut *core::ptr::addr_of_mut!(BIG2) };
            let size = size.min(big2.len());
            let (r0, mut cyc, mut bad, mut errs) = (dock::sd::retries(), 0u64, 0usize, 0);
            for _ in 0..40 {
                big2[..size].fill(0);
                let c0 = k210::cycles();
                let got = fast.read(&e, 0, &mut big2[..size]);
                cyc += k210::cycles() - c0;
                match got {
                    Ok(n) if n == size => bad += (0..size).filter(|&i| big2[i] != big[i]).count(),
                    _ => errs += 1,
                }
            }
            let t = cyc as f32 / sysctl::cpu_hz() as f32;
            println!("{:<4} soak: 40 x {} bytes in {:.2} s ({:.0} KiB/s), {} retries, {} bytes wrong, {} failed reads",
                     if bad == 0 && errs == 0 { "ok" } else { "FAIL" }, size, t, 40.0 * size as f32 / 1024.0 / t,
                     dock::sd::retries() - r0, bad, errs);
            let f = models.open_file_in_dir("F0DEAD.KPN", Mode::ReadOnly).unwrap();
            let k = f.read(buf).unwrap();
            println!("{:<4} slow path after tune: {} bytes match", if buf[..k] == big[..k] { "ok" } else { "FAIL" }, k);
            f.close().unwrap();
        }
    }
    println!("sdtest done");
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
