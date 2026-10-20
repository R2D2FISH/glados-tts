//! Does the Dock wire the SD card's DAT1/DAT2 to the K210? Bit-bangs the card's native SD bus on the
//! SPI pins (CLK 27, CMD = MOSI 28, DAT0 = MISO 26, DAT3 = CS 29), reads a FAT sector in 1-bit mode,
//! switches the card to 4-bit (ACMD6) and reads it again while sampling every pad. A pad carrying the
//! predicted DAT1 / DAT2 stream is wired; if none does, 4-bit transfers are impossible on this board.
//! The card must be freshly powered (USB replug): once in SPI mode it ignores the native bus until
//! power is cycled.
#![no_std]
#![no_main]

use k210::{fpioa, gpiohs, println, sysctl, Function};
use k210_rt as _;

const CLK: u8 = 0;
const CMD: u8 = 1;
const D0: u8 = 2;
const D3: u8 = 3;
/// Pads left alone: console, ESP8285 (6 TX / 7 RX / 8 EN, kept off), the four SD pads.
const SKIP: [usize; 9] = [4, 5, 6, 7, 8, 26, 27, 28, 29];

static mut HALF: u64 = 0;

fn half() {
    let end = k210::cycles() + unsafe { HALF };
    while k210::cycles() < end {}
}

fn tick_out(bit: bool) {
    gpiohs::write(CLK, false);
    gpiohs::write(CMD, bit);
    half();
    gpiohs::write(CLK, true);
    half();
}

/// One clock; the card drives its outputs after the falling edge, so sample while CLK is high.
fn tick() {
    gpiohs::write(CLK, false);
    half();
    gpiohs::write(CLK, true);
}

fn tick_end() {
    half();
}

fn crc7(bytes: &[u8]) -> u8 {
    let mut crc = 0u8;
    for &b in bytes {
        for i in (0..8).rev() {
            let bit = (b >> i) & 1 ^ (crc >> 6) & 1;
            crc = (crc << 1) & 0x7f;
            if bit != 0 {
                crc ^= 0x09;
            }
        }
    }
    crc
}

fn send(idx: u8, arg: u32) {
    let mut f = [0x40 | idx, (arg >> 24) as u8, (arg >> 16) as u8, (arg >> 8) as u8, arg as u8, 0];
    f[5] = crc7(&f[..5]) << 1 | 1;
    gpiohs::set_output(CMD);
    for b in f {
        for i in (0..8).rev() {
            tick_out(b >> i & 1 != 0);
        }
    }
    gpiohs::set_input(CMD);
    tick();
    tick_end();
}

/// Read a response of `bits` bits (48 or 136) including the start bit; None after 200 idle clocks.
fn resp(bits: u32) -> Option<u128> {
    let mut n = 0;
    loop {
        tick();
        let b = gpiohs::read(CMD);
        tick_end();
        if !b {
            break;
        }
        n += 1;
        if n > 200 {
            return None;
        }
    }
    let mut v = 0u128;
    for _ in 1..bits {
        tick();
        v = v << 1 | gpiohs::read(CMD) as u128;
        tick_end();
    }
    for _ in 0..8 {
        tick();
        tick_end();
    }
    Some(v)
}

fn cmd(idx: u8, arg: u32, bits: u32) -> Option<u128> {
    send(idx, arg);
    resp(bits)
}

/// 32-bit payload of a 48-bit response (start bit already consumed: 1 dir + 6 idx + 32 + 7 crc + 1 end).
fn r32(v: u128) -> u32 {
    (v >> 8) as u32
}

fn pads() -> u64 {
    let f = unsafe { &*k210::pac::Fpioa::ptr() };
    let mut m = 0u64;
    for i in 0..48 {
        m |= (f.io(i).read().pad_di().bit() as u64) << i;
    }
    m
}

/// Clock until DAT0 shows the start bit, then call `f` once per following clock (CLK high).
fn data<F: FnMut(usize)>(clocks: usize, mut f: F) -> bool {
    let mut n = 0u32;
    loop {
        tick();
        let b = gpiohs::read(D0);
        tick_end();
        if !b {
            break;
        }
        n += 1;
        if n > 200_000 {
            return false;
        }
    }
    for k in 0..clocks {
        tick();
        f(k);
        tick_end();
    }
    for _ in 0..8 {
        tick();
        tick_end();
    }
    true
}

/// CMD17 and its data block. The block may start while the R1 response is still on CMD (the bus
/// allows the overlap), so watch DAT0 from the end of the command on and leave the response unparsed.
fn read_block<F: FnMut(usize)>(lba: u32, clocks: usize, f: F) -> bool {
    send(17, lba);
    data(clocks, f)
}

fn read_1bit(lba: u32, blk: &mut [u8; 512]) -> bool {
    blk.fill(0);
    read_block(lba, 512 * 8 + 17, |k| {
        if k < 4096 && gpiohs::read(D0) {
            blk[k / 8] |= 0x80 >> (k % 8);
        }
    })
}

static mut CAP: [u64; 1041] = [0; 1041];

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    unsafe { HALF = sysctl::cpu_hz() as u64 / 400_000 }; // 200 kHz bus
    println!("\nsdprobe: cpu {} Hz", sysctl::cpu_hz());

    for (pin, f, ch) in [(27, Function::GPIOHS0, CLK), (28, Function::GPIOHS1, CMD), (26, Function::GPIOHS2, D0), (29, Function::GPIOHS3, D3)] {
        fpioa::set_function(pin, f);
        fpioa::set_pull(pin, 2);
        gpiohs::set_input(ch);
    }
    gpiohs::write(CLK, true);
    gpiohs::set_output(CLK);
    let fp = unsafe { &*k210::pac::Fpioa::ptr() };
    for i in (0..48).filter(|i| !SKIP.contains(i)) {
        // RESV0, input enable, pull-down: an unconnected pad reads a steady 0
        fp.io(i).write(|w| unsafe { w.bits(Function::RESV0 as u32 | 1 << 20 | 1 << 17) });
    }

    gpiohs::set_output(CMD);
    for _ in 0..80 {
        tick_out(true);
    }
    send(0, 0);
    for _ in 0..8 {
        tick();
        tick_end();
    }
    match cmd(8, 0x1aa, 48) {
        Some(r) if r32(r) & 0xfff == 0x1aa => println!("CMD8 ok: native SD bus answers"),
        Some(r) => println!("CMD8 odd reply {:#x}", r32(r)),
        None => {
            println!("FAIL CMD8: no reply on the native bus (card still in SPI mode? replug USB to power-cycle it)");
            k210::idle()
        }
    }
    let mut ocr = 0;
    for _ in 0..2000 {
        cmd(55, 0, 48);
        if let Some(r) = cmd(41, 0x40ff_8000, 48) {
            ocr = r32(r);
            if ocr & 0x8000_0000 != 0 {
                break;
            }
        }
    }
    println!("OCR {:#010x}{}", ocr, if ocr & 0x4000_0000 != 0 { " (SDHC)" } else { "" });
    let cid = cmd(2, 0, 136).unwrap_or(0);
    println!("CID {:#034x}", cid);
    let rca = cmd(3, 0, 48).map(|r| r32(r) >> 16).unwrap_or(0);
    println!("RCA {:#06x}", rca);
    cmd(7, rca << 16, 48);
    while !gpiohs::read(D0) {
        tick();
        tick_end();
    }

    let mut blk = [0u8; 512];
    if !read_1bit(0, &mut blk) {
        println!("FAIL 1-bit read of LBA 0");
        k210::idle()
    }
    let part = u32::from_le_bytes(blk[0x1c6..0x1ca].try_into().unwrap());
    println!("MBR sig {:02x}{:02x}, partition at {}", blk[510], blk[511], part);
    let fat = 0; // the MBR: boot code, partition entry and 55aa put ones on every line
    let ones: u32 = blk.iter().map(|b| b.count_ones()).sum();
    println!("test block LBA {}, {} one bits", fat, ones);

    cmd(55, rca << 16, 48);
    match cmd(6, 2, 48) {
        Some(r) => println!("ACMD6 (4-bit) status {:#x}", r32(r)),
        None => println!("ACMD6: no reply"),
    }
    let cap = unsafe { &mut *core::ptr::addr_of_mut!(CAP) };
    let ok = read_block(fat, 1041, |k| {
        cap[k] = pads() | (gpiohs::read(D0) as u64) << 48 | (gpiohs::read(D3) as u64) << 49;
    });
    if !ok {
        println!("FAIL no start bit in 4-bit mode");
        k210::idle()
    }

    // nibble k (k = 0..1023): high nibble of byte k/2 first; DATn carries bit n of the nibble
    let want = |k: usize, line: u32| -> bool { (blk[k / 2] >> (if k % 2 == 0 { 4 } else { 0 }) >> line) & 1 != 0 };
    for (name, line) in [("DAT0", 0u32), ("DAT1", 1), ("DAT2", 2), ("DAT3", 3)] {
        let n1 = (0..1024).filter(|&k| want(k, line)).count();
        print_matches(name, line, n1, cap, &want);
    }
    let mut shown = 0;
    for k in 0..1041 {
        let exp = if k < 1024 { (blk[k / 2] >> (if k % 2 == 0 { 4 } else { 0 })) & 15 } else { 0xff };
        let got = (cap[k] >> 48 & 1) | (cap[k] >> 49 & 1) << 3;
        if (exp != 0 || got != 0) && shown < 48 {
            println!("  clk {k:4}: want {exp:x}  DAT0 {} DAT3 {}", got & 1, got >> 3);
            shown += 1;
        }
    }
    let toggled: u64 = cap.windows(2).fold(0, |a, w| a | (w[0] ^ w[1]));
    println!("pads that toggled during the 4-bit read: {}", list(toggled & ((1 << 48) - 1)));
    println!("sdprobe done");
    k210::idle()
}

fn print_matches(name: &str, line: u32, n1: usize, cap: &[u64], want: &dyn Fn(usize, u32) -> bool) {
    let mut best = (0usize, 0usize);
    let mut found = 0u64;
    for p in 0..50 {
        let m = (0..1024).filter(|&k| (cap[k] >> p & 1 != 0) == want(k, line)).count();
        if m > best.1 {
            best = (p, m);
        }
        if m >= 1020 {
            found |= 1 << p;
        }
    }
    println!("{name}: {n1} ones expected; pads matching >= 1020/1024: {} (best pad {} at {}/1024)",
             list(found), label(best.0), best.1);
}

fn label(p: usize) -> &'static str {
    const N: [&str; 50] = ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12", "13", "14", "15", "16",
        "17", "18", "19", "20", "21", "22", "23", "24", "25", "26", "27", "28", "29", "30", "31", "32", "33", "34",
        "35", "36", "37", "38", "39", "40", "41", "42", "43", "44", "45", "46", "47", "gpiohs-DAT0", "gpiohs-DAT3"];
    N[p]
}

fn list(m: u64) -> heapless_list::L {
    heapless_list::L(m)
}

mod heapless_list {
    pub struct L(pub u64);
    impl core::fmt::Display for L {
        fn fmt(&self, f: &mut core::fmt::Formatter) -> core::fmt::Result {
            if self.0 == 0 {
                return f.write_str("none");
            }
            for p in 0..64 {
                if self.0 >> p & 1 != 0 {
                    write!(f, "{} ", super::label(p))?;
                }
            }
            Ok(())
        }
    }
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
