//! Speaker output while the line renders: samples go into a ring (gain applied on the way in); the DMA
//! block-done interrupt (hart 0) restarts I2S1 on the other of two short blocks and refills the finished one from the
//! ring, so playback never waits on the renderer. A line starts once PREFILL samples are queued (or it ends first);
//! an empty ring mid-line counts an underrun and re-buffers. The Dock's DAC wants right-justified frames and PLL2
//! running (memory: k210-speaker); a wrong I2S rate refuses to play at all.
use core::sync::atomic::{AtomicBool, AtomicU32, AtomicUsize, Ordering};
use k210::{dmac, fpioa, i2s, irq, sysctl, Function};

pub const RATE: u32 = 24_000;
const RING: usize = 8192; // samples (340 ms)
const BLK: usize = 256; // frames per DMA block (10.7 ms)
const PREFILL: usize = 4096;
const CH: u8 = 5; // the only channel with its own request-select register: the interrupt never races 0..4

static mut RING_BUF: [i16; RING] = [0; RING];
static mut BLOCKS: [[u32; 2 * BLK]; 2] = [[0; 2 * BLK]; 2];
static W: AtomicUsize = AtomicUsize::new(0); // samples written (main)
static R: AtomicUsize = AtomicUsize::new(0); // samples played (interrupt)
static PLAYING: AtomicBool = AtomicBool::new(false);
static OPEN: AtomicBool = AtomicBool::new(false); // a line is still rendering
static CUR: AtomicUsize = AtomicUsize::new(0); // the block the DMA is sending
pub static UNDERRUNS: AtomicU32 = AtomicU32::new(0);
static mut GAIN: f32 = 0.0;

fn block(k: usize) -> *mut u32 {
    dmac::uncached(unsafe { core::ptr::addr_of_mut!(BLOCKS[k]) } as *mut u32)
}

fn fill(k: usize) {
    let b = block(k);
    let ring = unsafe { &*core::ptr::addr_of!(RING_BUF) };
    let (w, mut r) = (W.load(Ordering::Acquire), R.load(Ordering::Relaxed));
    let playing = PLAYING.load(Ordering::Acquire);
    for j in 0..BLK {
        let s = if playing && r < w {
            r += 1;
            ring[(r - 1) % RING]
        } else {
            0
        };
        let v = s as u16 as u32;
        unsafe {
            b.add(2 * j).write_volatile(v);
            b.add(2 * j + 1).write_volatile(v);
        }
    }
    R.store(r, Ordering::Release);
    if playing && r == w {
        PLAYING.store(false, Ordering::Release);
        if OPEN.load(Ordering::Acquire) {
            UNDERRUNS.fetch_add(1, Ordering::Relaxed);
        }
    }
}

fn on_dma() {
    dmac::clear_irq(CH);
    let k = CUR.load(Ordering::Relaxed);
    i2s::tx_dma(i2s::Dev::I2s1, CH, block(k ^ 1), 2 * BLK);
    CUR.store(k ^ 1, Ordering::Relaxed);
    fill(k);
}

/// Start sending silence; gain in dB. Returns the I2S rate, or None (nothing enabled) if it is off by over 2%.
pub fn start(db: i32) -> Option<u32> {
    sysctl::pll2_audio();
    fpioa::set_function(dock::pins::SPK_DATA, Function::I2S1_OUT_D1);
    fpioa::set_function(dock::pins::SPK_BCK, Function::I2S1_SCLK);
    fpioa::set_function(dock::pins::SPK_WS, Function::I2S1_WS);
    i2s::init(i2s::Dev::I2s1);
    let rate = i2s::set_rate(i2s::Dev::I2s1, RATE);
    if rate.abs_diff(RATE) > RATE / 50 {
        return None;
    }
    unsafe { GAIN = libm::powf(10.0, db.min(0) as f32 / 20.0) };
    i2s::tx_enable(i2s::Dev::I2s1, 1, i2s::Align::Right);
    fill(0);
    fill(1);
    irq::init();
    irq::register(irq::source::DMA0 + CH as usize, 1, on_dma);
    dmac::enable_block_irq(CH);
    i2s::tx_dma(i2s::Dev::I2s1, CH, block(0), 2 * BLK);
    Some(rate)
}

pub fn begin_line() {
    OPEN.store(true, Ordering::Release);
}

/// Queue samples, waiting while the ring is full.
pub fn push(s: &[i16]) {
    let ring = unsafe { &mut *core::ptr::addr_of_mut!(RING_BUF) };
    let g = unsafe { GAIN };
    let mut w = W.load(Ordering::Relaxed);
    for &v in s {
        while w - R.load(Ordering::Acquire) >= RING {
            PLAYING.store(true, Ordering::Release);
            crate::screen::tick();
        }
        ring[w % RING] = (v as f32 * g) as i16;
        w += 1;
        W.store(w, Ordering::Release);
        if w - R.load(Ordering::Relaxed) >= PREFILL {
            PLAYING.store(true, Ordering::Release);
        }
    }
}

/// The line is rendered: play out whatever is queued.
pub fn end_line() {
    OPEN.store(false, Ordering::Release);
    if W.load(Ordering::Acquire) > R.load(Ordering::Acquire) {
        PLAYING.store(true, Ordering::Release);
    }
}

/// Samples played so far
pub fn played() -> usize {
    R.load(Ordering::Acquire)
}

/// Samples queued so far
pub fn written() -> usize {
    W.load(Ordering::Acquire)
}

/// The peak of what is playing now, 0..=32767 before the gain
pub fn level() -> u32 {
    let ring = unsafe { &*core::ptr::addr_of!(RING_BUF) };
    let r = R.load(Ordering::Acquire);
    let g = unsafe { GAIN };
    let peak = (r.saturating_sub(256)..r).fold(0u32, |a, k| a.max(ring[k % RING].unsigned_abs() as u32));
    if g > 0.0 { ((peak as f32 / g) as u32).min(32767) } else { 0 }
}

/// Static between two voices: filtered noise under a raised-cosine envelope, `n` samples at about `amp` before the gain.
pub fn push_static(n: usize, amp: f32, seed: &mut u32) {
    let (mut prev, mut buf) = (0.0f32, [0i16; 256]);
    let mut k = 0;
    while k < n {
        let m = (n - k).min(buf.len());
        for (j, b) in buf[..m].iter_mut().enumerate() {
            *seed ^= *seed << 13;
            *seed ^= *seed >> 17;
            *seed ^= *seed << 5;
            let x = (*seed >> 16) as i16 as f32 / 32768.0;
            let e = libm::sinf(core::f32::consts::PI * (k + j) as f32 / n as f32);
            *b = ((x - 0.7 * prev) * e * amp) as i16;
            prev = x;
        }
        push(&buf[..m]);
        k += m;
    }
}

/// Wait until everything queued has played.
pub fn drain() {
    while R.load(Ordering::Acquire) < W.load(Ordering::Acquire) {
        crate::screen::tick();
    }
}
