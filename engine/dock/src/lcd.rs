//! Maix Dock LCD: ST7789, 320x240, 8-bit 8080 bus driven by SPI0 in octal mode (SCLK = WR strobe,
//! data on the DVP pads via sysctl misc.spi_dvp_data_enable). Pins: 36 CS (SPI0_SS3), 37 RST
//! (GPIOHS30), 38 DC (GPIOHS31), 39 WR (SPI0_SCLK). I/O banks 6/7 run at 1.8 V.
//!
//! Pixels go out by DMA (channel 2) from a 320x240 RGB565 framebuffer, two pixels per u32 word
//! ((left << 16) | right, sent MSB first). The CPU only touches the framebuffer through the uncached
//! SRAM alias, so the DMAC always sees what was drawn. `flush` sends it and waits; `flush_from(buf)` +
//! `wait()` send a frame of the caller's while the next one is drawn.
use embedded_graphics_core::{draw_target::DrawTarget, geometry::{OriginDimensions, Size}, pixelcolor::{Rgb565, raw::RawU16}, prelude::RawData, Pixel};
use k210::dmac::{self, Burst, Dir, Request, Width};
use core::sync::atomic::{AtomicBool, Ordering};
use k210::{fpioa, gpiohs, pac, sysctl, Function};

pub const W: usize = 320;
pub const H: usize = 240;
const DR: usize = 0x5200_0060; // SPI0 dr[0]
const DMA_CH: u8 = 2;
const SS3: u32 = 1 << 3;
const RST: u8 = 30;
const DC: u8 = 31;

static mut FB: [u32; W * H / 2] = [0; W * H / 2];
static IN_FLIGHT: AtomicBool = AtomicBool::new(false);
/// Start of the AI SRAM (cached view); the main SRAM is below it.
const AI_SRAM: usize = 0x8060_0000;

fn spi0() -> &'static pac::spi0::RegisterBlock {
    unsafe { &*pac::Spi0::ptr() }
}

fn fb() -> *mut u32 {
    dmac::uncached(core::ptr::addr_of_mut!(FB) as *mut u32)
}

fn ms(n: u64) {
    k210::delay_us(n * 1000);
}

/// Octal frame format, transmit-only, `bits` per frame, and the non-standard phase config.
fn config(bits: u32, spi_ctrlr0: u32) {
    let r = spi0();
    r.ssienr().write(|w| unsafe { w.bits(0) });
    r.ctrlr0().write(|w| unsafe { w.bits((3 << 21) | ((bits - 1) << 16) | (1 << 8)) });
    r.spi_ctrlr0().write(|w| unsafe { w.bits(spi_ctrlr0) });
}

fn finish() {
    let r = spi0();
    while r.sr().read().bits() & 0x5 != 0x4 {} // TX FIFO empty, not busy
    r.ser().write(|w| unsafe { w.bits(0) });
    r.ssienr().write(|w| unsafe { w.bits(0) });
}

/// Short writes (commands, parameters) through the FIFO.
fn send_fifo(words: &[u32]) {
    let r = spi0();
    for chunk in words.chunks(32) {
        r.dmacr().write(|w| unsafe { w.bits(0) });
        r.ssienr().write(|w| unsafe { w.bits(1) });
        for &v in chunk {
            r.dr(0).write(|w| unsafe { w.bits(v) });
        }
        r.ser().write(|w| unsafe { w.bits(SS3) });
        finish();
    }
}

fn cmd(c: u8) {
    gpiohs::write(DC, false);
    config(8, 0x202); // 8-bit instruction phase
    send_fifo(&[c as u32]);
}

fn data(bytes: &[u8]) {
    gpiohs::write(DC, true);
    config(8, 0x0A); // 8-bit "address" phase, as the SDK does for parameters
    let mut w = [0u32; 32];
    for chunk in bytes.chunks(32) {
        for (d, &b) in w.iter_mut().zip(chunk) {
            *d = b as u32;
        }
        send_fifo(&w[..chunk.len()]);
    }
}

/// Landscape, upright on the Maix Dock (user-checked 2026-10-16: 0x60 is rotated 180 degrees).
pub const MADCTL_DOCK: u8 = 0xA0;

pub struct Lcd {
    pub madctl: u8,
}

/// SPI0 WR clock: 15 MHz (ST7789 write cycle >= 66 ns) from PLL0 / 2; re-derived after a CPU change.
fn reclock(_cpu_hz: u32) {
    let r = spi0();
    let src = sysctl::pll0_hz() / 2;
    let en = r.ssienr().read().bits();
    r.ssienr().write(|w| unsafe { w.bits(0) });
    r.baudr().write(|w| unsafe { w.bits(((src.div_ceil(15_000_000)) + 1) & !1) });
    r.ssienr().write(|w| unsafe { w.bits(en) });
}

impl Lcd {
    pub fn new(madctl: u8) -> Self {
        let s = unsafe { &*pac::Sysctl::ptr() };
        s.power_sel().modify(|_, w| w.power_mode_sel6().set_bit().power_mode_sel7().set_bit()); // 1.8 V
        s.misc().modify(|_, w| w.spi_dvp_data_enable().set_bit());
        fpioa::set_function(36, Function::SPI0_SS3);
        fpioa::set_function(39, Function::SPI0_SCLK);
        fpioa::set_function(37, Function::GPIOHS30);
        fpioa::set_function(38, Function::GPIOHS31);
        gpiohs::set_output(DC);
        gpiohs::write(DC, true);
        gpiohs::set_output(RST);
        gpiohs::write(RST, false);
        // SPI0: clocks, reset, 15 MHz WR
        s.clk_en_cent().modify(|_, w| w.apb2_clk_en().set_bit());
        s.clk_en_peri().modify(|_, w| w.spi0_clk_en().set_bit());
        s.clk_th1().modify(|_, w| unsafe { w.spi0_clk().bits(0) });
        s.peri_reset().modify(|_, w| w.spi0_reset().set_bit());
        k210::delay_us(10);
        s.peri_reset().modify(|_, w| w.spi0_reset().clear_bit());
        let r = spi0();
        r.ssienr().write(|w| unsafe { w.bits(0) });
        r.imr().write(|w| unsafe { w.bits(0) });
        r.dmacr().write(|w| unsafe { w.bits(0) });
        r.dmatdlr().write(|w| unsafe { w.bits(0x10) });
        r.ser().write(|w| unsafe { w.bits(0) });
        r.endian().write(|w| unsafe { w.bits(0) });
        reclock(0);
        sysctl::on_cpu_change(reclock);
        ms(50);
        gpiohs::write(RST, true);
        ms(50);
        cmd(0x01); // software reset
        ms(50);
        cmd(0x11); // sleep out
        ms(120);
        cmd(0x3A); // pixel format
        data(&[0x55]); // RGB565
        ms(10);
        let lcd = Lcd { madctl };
        lcd.set_madctl(madctl);
        cmd(0x13); // normal display
        ms(10);
        cmd(0x29); // display on
        lcd
    }

    pub fn set_madctl(&self, m: u8) {
        cmd(0x36);
        data(&[m]);
    }

    fn window(&self, x0: u16, y0: u16, x1: u16, y1: u16) {
        cmd(0x2A);
        data(&[(x0 >> 8) as u8, x0 as u8, (x1 >> 8) as u8, x1 as u8]);
        cmd(0x2B);
        data(&[(y0 >> 8) as u8, y0 as u8, (y1 >> 8) as u8, y1 as u8]);
        cmd(0x2C);
    }

    /// Send the whole framebuffer (DMA, 38400 words) and wait for it (~10 ms at 15 MHz).
    pub fn flush(&self) {
        self.flush_from(unsafe { &*core::ptr::addr_of!(FB) });
        self.wait();
    }

    /// Start sending a whole frame from `buf` (W * H / 2 words, two pixels per word as in the
    /// framebuffer) and return at once; the DMA reads `buf` until `wait()` (or the next flush) sees it
    /// done, so draw the next frame elsewhere meanwhile. A transfer still in flight is waited for first.
    ///
    /// `buf` must be in the main SRAM: with the DMAC reading a frame from the AI SRAM while both harts
    /// also used the AI SRAM, the board locked up within a few frames (sm64-k210, 2026-10). Write it
    /// through the uncached alias (`dmac::uncached`), or the DMAC may read stale lines.
    pub fn flush_from(&self, buf: &'static [u32]) {
        self.flush_rows(0, H, buf);
    }

    /// `flush_from` for the rows y0..y0 + n only (W * n / 2 words): a strip of the screen.
    pub fn flush_rows(&self, y0: usize, n: usize, buf: &'static [u32]) {
        assert_eq!(buf.len(), W * n / 2, "lcd: a strip is W * n / 2 words");
        let a = buf.as_ptr() as usize;
        let cached = if a < 0x8000_0000 { a + 0x4000_0000 } else { a }; // from the uncached alias
        assert!(cached < AI_SRAM, "lcd: frame buffer {a:#x} is in the AI SRAM; use the main SRAM");
        self.wait();
        self.window(0, y0 as u16, W as u16 - 1, (y0 + n) as u16 - 1);
        gpiohs::write(DC, true);
        config(32, 0x22);
        let r = spi0();
        r.dmacr().write(|w| unsafe { w.bits(2) });
        r.ssienr().write(|w| unsafe { w.bits(1) });
        let src = dmac::uncached(buf.as_ptr() as *mut u32) as usize;
        dmac::start(DMA_CH, Dir::MemToPeriph(Request::Ssi0Tx), src, DR, true, false, Width::B32, Burst::M4, W * n / 2);
        r.ser().write(|w| unsafe { w.bits(SS3) });
        IN_FLIGHT.store(true, Ordering::Release);
    }

    /// True while a frame started by `flush_from` is still going out.
    pub fn busy(&self) -> bool {
        IN_FLIGHT.load(Ordering::Acquire) && dmac::busy(DMA_CH)
    }

    /// Wait for the frame in flight (if any) and release the bus (then commands work again).
    pub fn wait(&self) {
        if IN_FLIGHT.load(Ordering::Acquire) {
            dmac::wait(DMA_CH);
            finish();
            spi0().dmacr().write(|w| unsafe { w.bits(0) });
            IN_FLIGHT.store(false, Ordering::Release);
        }
    }
}

/// The framebuffer as an embedded-graphics draw target.
pub struct Frame;

impl Frame {
    pub fn clear_to(&mut self, c: Rgb565) {
        let v = RawU16::from(c).into_inner() as u32;
        let word = (v << 16) | v;
        let p = fb();
        for i in 0..W * H / 2 {
            unsafe { p.add(i).write_volatile(word) };
        }
    }

    #[inline]
    pub fn set(&mut self, x: usize, y: usize, c: Rgb565) {
        if x < W && y < H {
            let i = y * W + x;
            let p = unsafe { fb().add(i / 2) };
            let v = RawU16::from(c).into_inner() as u32;
            let old = unsafe { p.read_volatile() };
            let new = if i % 2 == 0 { (old & 0xffff) | (v << 16) } else { (old & 0xffff_0000) | v };
            unsafe { p.write_volatile(new) };
        }
    }
}

impl OriginDimensions for Frame {
    fn size(&self) -> Size {
        Size::new(W as u32, H as u32)
    }
}

impl DrawTarget for Frame {
    type Color = Rgb565;
    type Error = core::convert::Infallible;

    fn draw_iter<I: IntoIterator<Item = Pixel<Rgb565>>>(&mut self, pixels: I) -> Result<(), Self::Error> {
        for Pixel(p, c) in pixels {
            if p.x >= 0 && p.y >= 0 {
                self.set(p.x as usize, p.y as usize, c);
            }
        }
        Ok(())
    }
}
