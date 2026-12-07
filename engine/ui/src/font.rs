//! Monospace glyphs as row bitmaps (bit 7 = leftmost pixel), captured once from embedded-graphics' fonts through
//! its public drawing API.
use core::convert::Infallible;
use embedded_graphics::{
    mono_font::{MonoFont, MonoTextStyle},
    pixelcolor::BinaryColor,
    prelude::*,
    text::{Baseline, Text},
};

pub struct Font {
    pub w: usize,
    pub h: usize,
    rows: [[u8; 12]; 95], // ' '..='~'
}

struct Cap<'a>(&'a mut [u8; 12], usize);

impl OriginDimensions for Cap<'_> {
    fn size(&self) -> Size {
        Size::new(8, self.1 as u32)
    }
}

impl DrawTarget for Cap<'_> {
    type Color = BinaryColor;
    type Error = Infallible;
    fn draw_iter<I: IntoIterator<Item = Pixel<BinaryColor>>>(&mut self, pixels: I) -> Result<(), Infallible> {
        for Pixel(p, c) in pixels {
            if c.is_on() && (0..8).contains(&p.x) && (0..self.1 as i32).contains(&p.y) {
                self.0[p.y as usize] |= 0x80 >> p.x;
            }
        }
        Ok(())
    }
}

impl Font {
    pub fn new(f: &MonoFont) -> Font {
        let (w, h) = (f.character_size.width as usize, f.character_size.height as usize);
        assert!(w <= 8 && h <= 12);
        let mut font = Font { w, h, rows: [[0; 12]; 95] };
        let style = MonoTextStyle::new(f, BinaryColor::On);
        for (k, rows) in font.rows.iter_mut().enumerate() {
            let s = [b' ' + k as u8];
            let _ = Text::with_baseline(core::str::from_utf8(&s).unwrap(), Point::zero(), style, Baseline::Top).draw(&mut Cap(rows, h));
        }
        font
    }

    /// row y of glyph c (outside ' '..='~': blank)
    #[inline]
    pub fn row(&self, c: u8, y: usize) -> u8 {
        if (b' '..=b'~').contains(&c) { self.rows[(c - b' ') as usize][y] } else { 0 }
    }
}
