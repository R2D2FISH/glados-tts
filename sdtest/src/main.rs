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
