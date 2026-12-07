//! The Gutenberg demo's screen, hardware-free so the board (strips sent to the LCD by DMA) and the host preview
//! (uisim: whole frames into a video) draw it with the same code. 320 x 240 RGB565 in GLaDOS amber:
//!
//! - boot: a kernel-style log of the real start-up steps, then the Aperture logo drawn large, line by line
//! - main, laid out like the Portal end credits: a framed terminal on the left (23 x 18 cells of 6x12) typing each
//!   line as it is spoken, with a block cursor; a framed status panel top right; the logo small (4x6) below it;
//!   dimmed scanlines like the in-game monitors
//!
//! Nothing here allocates; `render(y0, rows, out)` draws any horizontal band, so the board needs only a strip buffer.
#![no_std]

pub mod font;
pub mod logo;
pub mod reveal;

use embedded_graphics::mono_font::ascii::{FONT_4X6, FONT_6X12};
use font::Font;

pub const W: usize = 320;
pub const H: usize = 240;
// panels in 6x12 cells: the left one 26 x 20 at x 0, the status one 26 x 10 at x 160; each framed by a row of '-'
// above and below and a '|' column at each side, the text inside one cell in
pub const COLS: usize = 23;
pub const ROWS: usize = 18;
const PANEL_COLS: usize = 26;
const TX: usize = 6; // terminal origin
const TY: usize = 12;
const STATUS_PX: usize = 160;
const LOGO_X: usize = 160;
const LOGO_Y: usize = 120;
pub const STATUS_ROWS: usize = 8;
const STATUS_COLS: usize = 24;
const SCANLINE: u32 = 150; // odd pixel rows at 150/256
pub const LOG_COLS: usize = 53;
pub const LOG_ROWS: usize = 20;

pub const AMBER: (u8, u8, u8) = (255, 182, 0);
pub const BG: (u8, u8, u8) = (6, 4, 0);

pub fn rgb565(r: u8, g: u8, b: u8) -> u16 {
    ((r as u16 >> 3) << 11) | ((g as u16 >> 2) << 5) | (b as u16 >> 3)
}

#[derive(Clone, Copy, PartialEq)]
pub enum Mode {
    Boot,
    Logo, // the large logo, `logo_rows` of it drawn
    Main,
}

pub struct Screen {
    pub mode: Mode,
    big: Font,
    small: Font,
    log: [[u8; LOG_COLS]; LOG_ROWS],
    log_n: usize,
    pub logo_rows: usize,
    cells: [[u8; COLS]; ROWS],
    row: usize,
    col: usize,
    pub status: [[u8; STATUS_COLS]; STATUS_ROWS],
    pub cursor: bool,
    /// foreground brightness, 0..=256 (256: full amber)
    pub bright: u16,
    pub scanlines: bool,
    /// the picture tears (rows shifted, blocks inverted): strength in pixels, 0 = off; a new seed for each frame
    pub glitch: u16,
    pub glitch_seed: u32,
}

fn mix(mut h: u32) -> u32 {
    h ^= h >> 16;
    h = h.wrapping_mul(0x7FEB_352D);
    h ^= h >> 15;
    h = h.wrapping_mul(0x846C_A68B);
    h ^ (h >> 16)
}

impl Screen {
    pub fn new() -> Screen {
        Screen {
            mode: Mode::Boot,
            big: Font::new(&FONT_6X12),
            small: Font::new(&FONT_4X6),
            log: [[b' '; LOG_COLS]; LOG_ROWS],
            log_n: 0,
            logo_rows: 0,
            cells: [[b' '; COLS]; ROWS],
            row: 0,
            col: 0,
            status: [[b' '; STATUS_COLS]; STATUS_ROWS],
            cursor: false,
            bright: 256,
            scanlines: true,
            glitch: 0,
            glitch_seed: 0,
        }
    }

    /// one boot-log line (scrolls)
    pub fn log(&mut self, s: &[u8]) {
        if self.log_n == LOG_ROWS {
            self.log.copy_within(1.., 0);
            self.log_n -= 1;
        }
        let r = &mut self.log[self.log_n];
        r.fill(b' ');
        for (d, &c) in r.iter_mut().zip(s) {
            *d = c;
        }
        self.log_n += 1;
    }

    pub fn set_status(&mut self, row: usize, s: &[u8]) {
        let r = &mut self.status[row];
        r.fill(b' ');
        for (d, &c) in r.iter_mut().zip(s) {
            *d = c;
        }
    }

    fn newline(&mut self) {
        self.col = 0;
        self.row += 1;
        if self.row == ROWS {
            self.cells.copy_within(1.., 0);
            self.cells[ROWS - 1].fill(b' ');
            self.row = ROWS - 1;
        }
    }

    /// an empty line between paragraphs (none at the top of the screen)
    pub fn paragraph(&mut self) {
        if self.col > 0 {
            self.newline();
        }
        if self.row > 0 {
            self.newline();
        }
    }

    /// types text[i], word-wrapping with the whole text known: a word that won't fit on the row starts the next
    pub fn type_char(&mut self, text: &[u8], i: usize) {
        let c = text[i];
        if c == b' ' {
            if self.col > 0 && self.col < COLS {
                self.cells[self.row][self.col] = b' ';
                self.col += 1;
            }
            return;
        }
        if i == 0 || text[i - 1] == b' ' {
            let len = text[i..].iter().take_while(|&&b| b != b' ').count();
            if self.col > 0 && self.col + len > COLS {
                self.newline();
            }
        }
        if self.col == COLS {
            self.newline();
        }
        self.cells[self.row][self.col] = c;
        self.col += 1;
    }

    /// before a new line of speech: a space if the row has text
    pub fn sentence_gap(&mut self) {
        if self.col > 0 && self.col < COLS {
            self.cells[self.row][self.col] = b' ';
            self.col += 1;
        }
    }

    fn fg(&self, dim: u32) -> u16 {
        let s = |c: u8, b: u8| ((b as u32 + (c as u32 - b as u32) * self.bright as u32 / 256) * dim / 256) as u8;
        rgb565(s(AMBER.0, BG.0), s(AMBER.1, BG.1), s(AMBER.2, BG.2))
    }

    fn frame(&self, x: usize, rows: usize, text: &mut impl FnMut(&Font, usize, usize, &[u8], Option<usize>)) {
        let dash = [b'-'; PANEL_COLS];
        text(&self.big, x, 0, &dash[1..PANEL_COLS - 1], None);
        text(&self.big, x, (rows - 1) * 12, &dash[1..PANEL_COLS - 1], None);
        for r in 1..rows - 1 {
            text(&self.big, x - 6, r * 12, b"|", None);
            text(&self.big, x + (PANEL_COLS - 2) * 6, r * 12, b"|", None);
        }
    }

    /// rows y0..y0 + n of the screen into out (n * W pixels)
    pub fn render(&self, y0: usize, n: usize, out: &mut [u16]) {
        let (fg, fg_dim) = (self.fg(256), self.fg(if self.scanlines { SCANLINE } else { 256 }));
        let bg_dim = if self.scanlines { rgb565((BG.0 as u32 * SCANLINE / 256) as u8, (BG.1 as u32 * SCANLINE / 256) as u8, 0) } else { rgb565(BG.0, BG.1, BG.2) };
        for (k, line) in out[..n * W].chunks_mut(W).enumerate() {
            line.fill(if (y0 + k) % 2 == 1 { bg_dim } else { rgb565(BG.0, BG.1, BG.2) });
        }
        let mut text = |font: &Font, x: usize, y: usize, s: &[u8], cursor: Option<usize>| {
            // one row of glyphs at (x, y), clipped to the band
            for py in y.max(y0)..(y + font.h).min(y0 + n) {
                let fg = if py % 2 == 1 { fg_dim } else { fg };
                let line = &mut out[(py - y0) * W..][..W];
                for (k, &c) in s.iter().enumerate() {
                    let bits = if cursor == Some(k) { 0xFF } else { font.row(c, py - y) };
                    if bits == 0 {
                        continue;
                    }
                    let x0 = x + k * font.w;
                    for b in 0..font.w {
                        if bits & (0x80 >> b) != 0 && x0 + b < W {
                            line[x0 + b] = fg;
                        }
                    }
                }
            }
        };
        match self.mode {
            Mode::Boot => {
                for r in 0..self.log_n {
                    text(&self.big, 2, 2 + r * 12, &self.log[r], None);
                }
            }
            Mode::Logo => {
                for r in 0..self.logo_rows.min(20) {
                    text(&self.big, (W - 240) / 2, r * 12, logo::LOGO[r].as_bytes(), None);
                }
            }
            Mode::Main => {
                self.frame(TX, ROWS + 2, &mut text);
                self.frame(STATUS_PX + 6, STATUS_ROWS + 2, &mut text);
                for r in 0..ROWS {
                    let cur = (self.cursor && r == self.row).then_some(self.col.min(COLS - 1));
                    text(&self.big, TX + 3, TY + r * 12, &self.cells[r], cur); // a little in from the '|'
                }
                for (r, l) in logo::LOGO.iter().enumerate() {
                    text(&self.small, LOGO_X, LOGO_Y + r * 6, l.as_bytes(), None);
                }
                for r in 0..STATUS_ROWS {
                    text(&self.big, STATUS_PX + 9, 12 + r * 12, &self.status[r], None);
                }
            }
        }
        if self.glitch > 0 {
            // rows in slices of 4 or 8: some slide sideways, a few get an inverted block
            for (k, line) in out[..n * W].chunks_mut(W).enumerate() {
                let y = y0 + k;
                let h = mix(self.glitch_seed ^ (y as u32 / 8).wrapping_mul(0x9E37_79B9));
                if h & 3 == 0 {
                    line.rotate_right(((h >> 8) as usize % (2 * self.glitch as usize + 1)).min(W - 1));
                }
                let b = mix(h ^ (y as u32 / 4));
                if b & 15 == 0 {
                    let x0 = (b >> 8) as usize % W;
                    let x1 = (x0 + 16 + (b >> 20) as usize % 96).min(W);
                    for p in line[x0..x1].iter_mut() {
                        *p = !*p;
                    }
                }
            }
        }
    }
}

impl Default for Screen {
    fn default() -> Self {
        Self::new()
    }
}
