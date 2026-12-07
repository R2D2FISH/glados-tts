//! The demo's screen (the `ui` crate) on the LCD while she speaks. Everything runs on hart 0 in `tick`, called whenever
//! it waits for the ring and after each rendered chunk, and never blocks: a frame goes out as BANDS strips by DMA, one
//! per tick, and the text types in step with the samples actually played (ui::reveal's schedule for each piece). A
//! piece's text stays queued until its first sample plays, since rendering runs ahead of the speaker by up to the ring.
use crate::audio;
use core::fmt::Write;
use dock::lcd::{Lcd, MADCTL_DOCK};
use k210::dmac;
use ui::{reveal, Mode, Screen, H, W};

const BAND: usize = 24;
const BANDS: usize = H / BAND;
const TXT: usize = 400;
const FRAME_MS: u64 = 33;
const VOICES: [&[u8]; 6] = [b"sarcasm", b"deadpan", b"announcer", b"", b"taunt", b"rant"];

struct Line {
    text: [u8; TXT],
    times: [u32; TXT],
    n: usize,
    start: usize, // samples written before it
    para: bool,
    voice: usize,
    no: usize,
}
const EMPTY: Line = Line { text: [0; TXT], times: [0; TXT], n: 0, start: 0, para: false, voice: 0, no: 0 };
static mut LINES: [Line; 3] = [EMPTY; 3];
static mut STRIP: [u16; W * BAND] = [0; W * BAND];
static mut WORDS: [u32; W * BAND / 2] = [0; W * BAND / 2];

struct St {
    lcd: Lcd,
    sc: Screen,
    cur: usize,     // LINES index being typed
    next: Option<usize>, // waiting for its first sample
    prep: usize,    // the slot `prepare` fills
    shown: usize,
    band: usize, // the next strip of this frame; BANDS: between frames
    next_frame: u64,
    frame_cycles: u64,
    glitch: (usize, usize), // sample range
    hz: u64,
}
static mut ST: Option<St> = None;

fn st() -> Option<&'static mut St> {
    unsafe { (*core::ptr::addr_of_mut!(ST)).as_mut() }
}

fn lines() -> &'static mut [Line; 3] {
    unsafe { &mut *core::ptr::addr_of_mut!(LINES) }
}

pub fn init(cpu: u32) {
    let lcd = Lcd::new(MADCTL_DOCK);
    let s = St { lcd, sc: Screen::new(), cur: 0, next: None, prep: 1, shown: 0, band: BANDS, next_frame: 0,
                 frame_cycles: FRAME_MS * cpu as u64 / 1000, glitch: (0, 0), hz: cpu as u64 };
    unsafe { *core::ptr::addr_of_mut!(ST) = Some(s) };
    frame();
}

/// One strip of the current picture, out by DMA (the last one still in flight is waited for)
fn send_band(s: &mut St, b: usize) {
    let (strip, words) = unsafe { (&mut *core::ptr::addr_of_mut!(STRIP), core::ptr::addr_of_mut!(WORDS) as *mut u32) };
    s.sc.render(b * BAND, BAND, strip);
    let w = dmac::uncached(words);
    for (k, p) in strip.chunks_exact(2).enumerate() {
        unsafe { w.add(k).write_volatile((p[0] as u32) << 16 | p[1] as u32) };
    }
    s.lcd.flush_rows(b * BAND, BAND, unsafe { &*core::ptr::slice_from_raw_parts(words as *const u32, W * BAND / 2) });
}

/// The whole picture, waiting for it (boot: nothing else is running)
fn frame() {
    let Some(s) = st() else { return };
    for b in 0..BANDS {
        s.lcd.wait();
        send_band(s, b);
    }
    s.lcd.wait();
}

/// A boot-log line, as `blog!`
pub fn log_fmt(a: core::fmt::Arguments) {
    struct B([u8; ui::LOG_COLS], usize);
    impl Write for B {
        fn write_str(&mut self, t: &str) -> core::fmt::Result {
            for &c in t.as_bytes() {
                if self.1 < self.0.len() {
                    self.0[self.1] = c;
                    self.1 += 1;
                }
            }
            Ok(())
        }
    }
    let mut b = B([b' '; ui::LOG_COLS], 0);
    let _ = b.write_fmt(a);
    if let Some(s) = st() {
        s.sc.log(&b.0[..b.1]);
    }
    frame();
}

/// The big logo line by line, then the main screen. The next line's preparation runs on hart 1 meanwhile.
pub fn logo_and_main(title: &[u8]) {
    let Some(s) = st() else { return };
    k210::delay_us(600_000);
    s.sc.mode = Mode::Logo;
    for r in 1..=20 {
        s.sc.logo_rows = r;
        frame();
        k210::delay_us(50_000);
    }
    k210::delay_us(1_500_000);
    s.sc.mode = Mode::Main;
    s.sc.set_status(0, b"APERTURE SCIENCE");
    let mut l = [b' '; 24];
    let _ = write!(Cur(&mut l, 0), "K210 TTS, {} MHz", s.hz / 1_000_000);
    s.sc.set_status(1, &l);
    s.sc.set_status(3, title);
    frame();
}

struct Cur<'a>(&'a mut [u8], usize);
impl Write for Cur<'_> {
    fn write_str(&mut self, t: &str) -> core::fmt::Result {
        for &c in t.as_bytes() {
            if self.1 < self.0.len() {
                self.0[self.1] = c;
                self.1 += 1;
            }
        }
        Ok(())
    }
}

/// The coming piece's text and reveal times, before hart 1 needs TOK and DUR again
pub fn prepare(text: &[u8], tok: &[u16], dur: &[u32], para: bool, voice: usize, no: usize) {
    let Some(s) = st() else { return };
    let l = &mut lines()[s.prep];
    l.n = text.len().min(TXT);
    l.text[..l.n].copy_from_slice(&text[..l.n]);
    reveal::schedule(&l.text[..l.n], tok, dur, &mut l.times[..l.n]);
    (l.para, l.voice, l.no) = (para, voice, no);
}

/// Its samples start after `start` written ones
pub fn start_line(start: usize) {
    let Some(s) = st() else { return };
    if s.next.is_some() {
        advance(s); // the one before it was shorter than the ring
    }
    lines()[s.prep].start = start;
    s.next = Some(s.prep);
    s.prep = (0..3).find(|&k| k != s.cur && Some(k) != s.next).unwrap();
}

fn finish(s: &mut St) {
    let l = &lines()[s.cur];
    while s.shown < l.n {
        s.sc.type_char(&l.text[..l.n], s.shown);
        s.shown += 1;
    }
}

fn advance(s: &mut St) {
    finish(s);
    let k = s.next.take().unwrap();
    s.cur = k;
    s.shown = 0;
    let l = &lines()[k];
    if l.para {
        s.sc.paragraph();
    } else {
        s.sc.sentence_gap();
    }
    let mut b = [b' '; 24];
    let mut c = Cur(&mut b, 0);
    let _ = c.write_str("voice: ");
    let _ = c.write_str(core::str::from_utf8(VOICES[l.voice]).unwrap_or("?"));
    s.sc.set_status(5, &b);
    let mut b = [b' '; 24];
    let _ = write!(Cur(&mut b, 0), "line {}", l.no + 1);
    s.sc.set_status(6, &b);
}

/// Capture mode: nothing plays, so nothing would ever be due
pub fn show_all() {
    let Some(s) = st() else { return };
    if s.next.is_some() {
        advance(s);
    }
    finish(s);
}

/// Screen glitch while the samples from..to play
pub fn glitch(from: usize, to: usize) {
    if let Some(s) = st() {
        s.glitch = (from, to);
    }
}

pub fn tick() {
    let Some(s) = st() else { return };
    if s.lcd.busy() {
        return;
    }
    s.lcd.wait();
    let r = audio::played();
    if s.next.is_some_and(|k| r > lines()[k].start) {
        advance(s);
    }
    let l = &lines()[s.cur];
    let ms = (r.saturating_sub(l.start) as u64 * 1000 / audio::RATE as u64) as u32;
    while s.shown < l.n && l.times[s.shown] <= ms && r > l.start {
        s.sc.type_char(&l.text[..l.n], s.shown);
        s.shown += 1;
    }
    if s.band == BANDS {
        let now = k210::cycles();
        if now < s.next_frame {
            return;
        }
        s.next_frame = now + s.frame_cycles;
        s.band = 0;
        let speaking = s.shown < l.n && r < audio::written();
        s.sc.cursor = speaking || (now * 2 / s.hz) % 2 == 0;
        // the panel breathes with her voice; in a glitch, it tears
        s.sc.bright = 210 + (audio::level() as u32 * 46 / 32768) as u16;
        let on = r >= s.glitch.0 && r < s.glitch.1;
        s.sc.glitch = if on { 12 } else { 0 };
        s.sc.glitch_seed = (now >> 16) as u32;
    }
    let b = s.band;
    send_band(s, b);
    s.band += 1;
}
