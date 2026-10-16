//! M3: LCD bring-up. Draws colour bars and labelled corners; each key on the console steps MADCTL
//! through the landscape candidates so the right orientation can be picked by eye.
#![no_std]
#![no_main]

use core::fmt::Write;
use dock::lcd::{Frame, Lcd, H, W};
use embedded_graphics::{
    mono_font::{ascii::FONT_10X20, ascii::FONT_6X10, MonoTextStyle},
    pixelcolor::Rgb565,
    prelude::*,
    primitives::{PrimitiveStyle, Rectangle, Triangle},
    text::Text,
};
use k210::{println, sysctl, uarths};
use k210_rt as _;

const CANDIDATES: [u8; 4] = [0xA0, 0x60, 0x20, 0xE0];

struct Buf<const N: usize>([u8; N], usize);
impl<const N: usize> Write for Buf<N> {
    fn write_str(&mut self, s: &str) -> core::fmt::Result {
        for b in s.bytes() {
            if self.1 < N {
                self.0[self.1] = b;
                self.1 += 1;
            }
        }
        Ok(())
    }
}
impl<const N: usize> Buf<N> {
    fn as_str(&self) -> &str {
        core::str::from_utf8(&self.0[..self.1]).unwrap_or("")
    }
}

fn draw(f: &mut Frame, madctl: u8, flush_ms: f32) {
    f.clear_to(Rgb565::BLACK);
    let bars = [Rgb565::RED, Rgb565::GREEN, Rgb565::BLUE, Rgb565::YELLOW, Rgb565::CYAN, Rgb565::MAGENTA, Rgb565::WHITE, Rgb565::new(8, 16, 8)];
    for (i, c) in bars.iter().enumerate() {
        Rectangle::new(Point::new(i as i32 * 40, 150), Size::new(40, 50)).into_styled(PrimitiveStyle::with_fill(*c)).draw(f).ok();
    }
    let big = MonoTextStyle::new(&FONT_10X20, Rgb565::WHITE);
    let small = MonoTextStyle::new(&FONT_6X10, Rgb565::new(31, 40, 0));
    Text::new("TOP LEFT", Point::new(4, 16), big).draw(f).ok();
    Text::new("BOTTOM RIGHT", Point::new(W as i32 - 124, H as i32 - 8), big).draw(f).ok();
    Triangle::new(Point::new(0, 0), Point::new(30, 0), Point::new(0, 30)).into_styled(PrimitiveStyle::with_fill(Rgb565::RED)).draw(f).ok();
    let mut s = Buf::<64>([0; 64], 0);
    let _ = write!(s, "glados-k210 | MADCTL 0x{madctl:02X}");
    Text::new(s.as_str(), Point::new(60, 70), big).draw(f).ok();
    let mut s = Buf::<64>([0; 64], 0);
    let _ = write!(s, "Rust, bare metal, DMA flush {flush_ms:.1} ms");
    Text::new(s.as_str(), Point::new(60, 100), small).draw(f).ok();
    Text::new("bars: R G B Y C M W gray", Point::new(60, 120), small).draw(f).ok();
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    let mut idx = 0;
    let lcd = Lcd::new(dock::lcd::MADCTL_DOCK);
    let mut f = Frame;
    draw(&mut f, CANDIDATES[idx], 0.0);
    let c0 = k210::cycles();
    lcd.flush();
    let t = (k210::cycles() - c0) as f32 / sysctl::cpu_hz() as f32 * 1000.0;
    draw(&mut f, CANDIDATES[idx], t);
    lcd.flush();
    println!("lcdtest: MADCTL 0x{:02X}, full-frame DMA flush {:.2} ms. Send a key to try the next orientation.", CANDIDATES[idx], t);
    loop {
        if uarths::getc().is_some() {
            idx = (idx + 1) % CANDIDATES.len();
            lcd.set_madctl(CANDIDATES[idx]);
            draw(&mut f, CANDIDATES[idx], t);
            lcd.flush();
            println!("MADCTL 0x{:02X}", CANDIDATES[idx]);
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
