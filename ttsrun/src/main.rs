//! The TTS student's decoder + spectral head on the board: glados-tts tools/k210/tts_export.py writes /TTS on the SD
//! card (the KPU decoder chain DEC.KPN with its output dequantization DECQ.BIN, the head weights HEADW.BIN, and test
//! lines LINEn.BIN: the decoder's input map, ready for the AI SRAM, and the F0 / energy track). Per line: the input map
//! goes straight into the AI SRAM, the 33-layer decoder runs on the KPU and leaves its output there; the head reads
//! decoder frames out of the AI SRAM as it goes (dequantized, a few cached), up-samples x2, projects (both harts,
//! hand-scheduled asm), and per frame does the source STFT, HN glue with hashed noise phases (lowbias32 of
//! frame * 257 + bin, the same as tts_export.noise_phases), irfft and overlap-add (both harts). The harmonic source is
//! generated a chunk ahead into a ring and the overlap-add ring releases finished samples, streamed to /TTS/OUTn.RAW,
//! so memory doesn't grow with the line. `tts_export.py --compare` checks the outputs against the host reference
//! (int8 KPU simulation + head_ref.py). Build for the lp64f target (README): the K210 FPU doesn't NaN-box.
#![no_std]
#![no_main]

use core::sync::atomic::{AtomicU32, Ordering};
use embedded_sdmmc::{Mode, VolumeIdx};
use k210::{kpu, println, sysctl};
use k210_rt as _;

const NFFT: usize = 512;
const HALF: usize = NFFT / 2;
const BINS: usize = 257;
const CH: usize = 384;
const OUT: usize = 4 * BINS;
const SPLIT: usize = OUT / 2 / 2 * 2; // hart 0 rows 0..SPLIT, hart 1 SPLIT..OUT (even counts)
const FB: usize = 8; // head frames per chunk (projection pass)
const SD_DIR: &str = "TTS";
const MAX_T: usize = 2100; // decoder frames per line (~22 s)
const MAX_T2: usize = 2 * MAX_T;
const MAX_LAYERS: usize = 64;
const SRC_RING: usize = 4096; // harmonic source samples kept (a chunk needs (FB - 1) * h2 + NFFT)
const ACC_N: usize = FB * 128 + NFFT; // overlap-add window: one chunk of frames
const PCM_BUF: usize = 8192; // samples per SD write
const NOISE_SEED: u32 = 0x9E37_79B9;

#[repr(C, align(256))]
struct Bytes<const N: usize>([u8; N]);
static mut BLOB: Bytes<{ 2700 << 10 }> = Bytes([0; 2700 << 10]); // the decoder chain's blob, read here via the uncached alias
static mut HEADW: Bytes<{ 1600 << 10 }> = Bytes([0; 1600 << 10]);
static mut SMALL: Bytes<{ 64 << 10 }> = Bytes([0; 64 << 10]); // headers, DECQ, a line's f0e
static mut SRC: [f32; SRC_RING] = [0.0; SRC_RING];
static mut ACC: [f32; ACC_N] = [0.0; ACC_N];
static mut PCM: [i16; PCM_BUF] = [0; PCM_BUF];
static mut XT: [[f32; FB]; CH] = [[0.0; FB]; CH]; // the chunk's head inputs, interleaved by frame
static mut HD: [[f32; FB]; OUT] = [[0.0; FB]; OUT]; // projection outputs
static mut YB: [[f32; NFFT]; FB] = [[0.0; NFFT]; FB]; // the chunk's windowed irfft frames
static mut F0F: [f64; MAX_T2] = [0.0; MAX_T2]; // per head frame: max(exp(log F0), 50)
static mut VF: [f64; MAX_T2] = [0.0; MAX_T2]; // per head frame: sigmoid(voicing logit)
static mut F0E: [f32; 3 * MAX_T] = [0.0; 3 * MAX_T];
static mut UP: [[f32; CH]; FB + 2] = [[0.0; CH]; FB + 2]; // 15 KB: off the 64 KB stack
static mut DEC_CACHE: [[f32; CH]; 8] = [[0.0; CH]; 8]; // dequantized decoder frames (DecOut)

fn f32s(b: &[u8], off: usize, n: usize) -> &[f32] {
    assert!(off % 4 == 0 && off + 4 * n <= b.len());
    unsafe { core::slice::from_raw_parts(b.as_ptr().add(off) as *const f32, n) }
}
fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}

// ---- fast maths ----
#[inline(always)]
fn fsqrt(x: f32) -> f32 {
    let r: f32;
    unsafe { core::arch::asm!("fsqrt.s {0}, {1}", out(freg) r, in(freg) x, options(pure, nomem, nostack)) };
    r
}

#[inline(always)]
fn roundf(x: f32) -> f32 {
    libm::floorf(x + 0.5)
}

/// e^x, |rel err| ~1e-7 over the clamp range [-87, 88].
#[inline(always)]
fn exp_fast(x: f32) -> f32 {
    let x = x.clamp(-87.0, 88.0);
    let n = roundf(x * core::f32::consts::LOG2_E);
    let f = x - n * 0.693_145_75 - n * 1.428_606_8e-6;
    let p = 1.0 + f * (1.0 + f * (0.5 + f * (1.0 / 6.0 + f * (1.0 / 24.0 + f * (1.0 / 120.0 + f * (1.0 / 720.0))))));
    p * f32::from_bits((((n as i32) + 127) as u32) << 23)
}

/// (sin x, cos x) for moderate |x| (the noise phases, [0, 2 pi)): quadrant reduction, |err| ~1e-7.
#[inline(always)]
fn sincos_fast(x: f32) -> (f32, f32) {
    let k = roundf(x * core::f32::consts::FRAC_2_PI);
    let r = ((x - k * 1.570_312_5) - k * 4.837_513e-4) - k * 7.549_79e-8;
    let r2 = r * r;
    let s = r + r * r2 * (-1.0 / 6.0 + r2 * (1.0 / 120.0 + r2 * (-1.0 / 5040.0 + r2 * (1.0 / 362_880.0))));
    let c = 1.0 + r2 * (-0.5 + r2 * (1.0 / 24.0 + r2 * (-1.0 / 720.0 + r2 * (1.0 / 40320.0))));
    match (k as i32) & 3 {
        0 => (s, c),
        1 => (c, -s),
        2 => (-s, -c),
        _ => (-c, s),
    }
}

/// sin x in f64 for |x| up to ~1e4 (the harmonic source's K phi / 2): Cody-Waite quadrant reduction, Taylor to x^15.
#[inline(always)]
fn sin_f64(x: f64) -> f64 {
    let k = libm::floor(x * core::f64::consts::FRAC_2_PI + 0.5);
    let r = (x - k * 1.570_796_326_734_125_6) - k * 6.077_100_506_506_192e-11;
    let r2 = r * r;
    let s = r * (1.0 + r2 * (-1.0 / 6.0 + r2 * (1.0 / 120.0 + r2 * (-1.0 / 5040.0 + r2 * (1.0 / 362_880.0
        + r2 * (-1.0 / 39_916_800.0 + r2 * (1.0 / 6_227_020_800.0 + r2 * (-1.0 / 1_307_674_368_000.0))))))));
    let c = 1.0 + r2 * (-0.5 + r2 * (1.0 / 24.0 + r2 * (-1.0 / 720.0 + r2 * (1.0 / 40320.0 + r2 * (-1.0 / 3_628_800.0
        + r2 * (1.0 / 479_001_600.0 + r2 * (-1.0 / 87_178_291_200.0 + r2 * (1.0 / 20_922_789_888_000.0))))))));
    match (k as i64) & 3 {
        0 => s,
        1 => c,
        2 => -s,
        _ => -c,
    }
}

// ---- projection: 2 rows x 8 frames, hand-scheduled asm (dot2x8): ~1.9 cycles/MAC per hart ----
struct Weights {
    w: &'static [f32], // [OUT][CH], 64-byte aligned rows
    b: &'static [f32], // [OUT]
}
static mut WEIGHTS: Option<Weights> = None;

/// Two weight rows against the chunk's 8 interleaved frames, hand-scheduled: per input c all 10 loads (2 weights, 8
/// frame values) issue before the 16 fmadd.s, so no fmadd waits on its load. The compiler's version interleaved
/// each load with its use and stalled the in-order core: 6.3 cycles/MAC against 1-cycle fmadd and 1.4-cycle L1 /
/// 3.2-cycle streaming loads (headbench asm probes).
#[inline(always)]
fn dot2x8(xt: *const f32, r0: *const f32, r1: *const f32) -> ([f32; 8], [f32; 8]) {
    let (mut a0, mut a1, mut a2, mut a3, mut a4, mut a5, mut a6, mut a7) = (0f32, 0f32, 0f32, 0f32, 0f32, 0f32, 0f32, 0f32);
    let (mut b0, mut b1, mut b2, mut b3, mut b4, mut b5, mut b6, mut b7) = (0f32, 0f32, 0f32, 0f32, 0f32, 0f32, 0f32, 0f32);
    unsafe {
        core::arch::asm!(
            "2:",
            "flw {w0}, 0({p0})", "flw {w1}, 0({p1})",
            "flw {x0}, 0({px})", "flw {x1}, 4({px})", "flw {x2}, 8({px})", "flw {x3}, 12({px})",
            "flw {x4}, 16({px})", "flw {x5}, 20({px})", "flw {x6}, 24({px})", "flw {x7}, 28({px})",
            "addi {p0}, {p0}, 4", "addi {p1}, {p1}, 4", "addi {px}, {px}, 32",
            "fmadd.s {a0}, {w0}, {x0}, {a0}", "fmadd.s {b0}, {w1}, {x0}, {b0}",
            "fmadd.s {a1}, {w0}, {x1}, {a1}", "fmadd.s {b1}, {w1}, {x1}, {b1}",
            "fmadd.s {a2}, {w0}, {x2}, {a2}", "fmadd.s {b2}, {w1}, {x2}, {b2}",
            "fmadd.s {a3}, {w0}, {x3}, {a3}", "fmadd.s {b3}, {w1}, {x3}, {b3}",
            "fmadd.s {a4}, {w0}, {x4}, {a4}", "fmadd.s {b4}, {w1}, {x4}, {b4}",
            "fmadd.s {a5}, {w0}, {x5}, {a5}", "fmadd.s {b5}, {w1}, {x5}, {b5}",
            "fmadd.s {a6}, {w0}, {x6}, {a6}", "fmadd.s {b6}, {w1}, {x6}, {b6}",
            "fmadd.s {a7}, {w0}, {x7}, {a7}", "fmadd.s {b7}, {w1}, {x7}, {b7}",
            "addi {n}, {n}, -1", "bnez {n}, 2b",
            a0 = inout(freg) a0, a1 = inout(freg) a1, a2 = inout(freg) a2, a3 = inout(freg) a3,
            a4 = inout(freg) a4, a5 = inout(freg) a5, a6 = inout(freg) a6, a7 = inout(freg) a7,
            b0 = inout(freg) b0, b1 = inout(freg) b1, b2 = inout(freg) b2, b3 = inout(freg) b3,
            b4 = inout(freg) b4, b5 = inout(freg) b5, b6 = inout(freg) b6, b7 = inout(freg) b7,
            w0 = out(freg) _, w1 = out(freg) _,
            x0 = out(freg) _, x1 = out(freg) _, x2 = out(freg) _, x3 = out(freg) _,
            x4 = out(freg) _, x5 = out(freg) _, x6 = out(freg) _, x7 = out(freg) _,
            p0 = inout(reg) r0 => _, p1 = inout(reg) r1 => _, px = inout(reg) xt => _, n = inout(reg) CH => _,
            options(nostack, readonly),
        );
    }
    ([a0, a1, a2, a3, a4, a5, a6, a7], [b0, b1, b2, b3, b4, b5, b6, b7])
}

#[inline(never)]
fn proj_rows(o0: usize, o1: usize) {
    let wt = unsafe { (*core::ptr::addr_of!(WEIGHTS)).as_ref().unwrap() };
    let (w, bias) = (wt.w, wt.b);
    let xt = unsafe { &*core::ptr::addr_of!(XT) };
    let out = unsafe { &mut *core::ptr::addr_of_mut!(HD) };
    let mut o = o0;
    while o < o1 {
        let (a, b) = dot2x8(xt.as_ptr() as *const f32, w[o * CH..].as_ptr(), w[(o + 1) * CH..].as_ptr());
        let [a0, a1, a2, a3, a4, a5, a6, a7] = a;
        let [b0, b1, b2, b3, b4, b5, b6, b7] = b;
        let (c0, c1) = (bias[o], bias[o + 1]);
        out[o] = [a0 + c0, a1 + c0, a2 + c0, a3 + c0, a4 + c0, a5 + c0, a6 + c0, a7 + c0];
        out[o + 1] = [b0 + c1, b1 + c1, b2 + c1, b3 + c1, b4 + c1, b5 + c1, b6 + c1, b7 + c1];
        o += 2;
    }
}

// ---- real FFT pair (headbench, checked against a direct DFT on the board) ----
struct Fft {
    tw: [(f32, f32); HALF / 2],
    rev: [u16; HALF],
    rt: [(f32, f32); HALF + 1],
}

impl Fft {
    fn new() -> Self {
        let mut f = Fft { tw: [(0.0, 0.0); HALF / 2], rev: [0; HALF], rt: [(0.0, 0.0); HALF + 1] };
        for k in 0..HALF / 2 {
            let a = -2.0 * core::f64::consts::PI * k as f64 / HALF as f64;
            f.tw[k] = (libm::cos(a) as f32, libm::sin(a) as f32);
        }
        let bits = HALF.trailing_zeros();
        for i in 0..HALF {
            f.rev[i] = ((i as u32).reverse_bits() >> (32 - bits)) as u16;
        }
        for k in 0..=HALF {
            let a = -2.0 * core::f64::consts::PI * k as f64 / NFFT as f64;
            f.rt[k] = (libm::cos(a) as f32, libm::sin(a) as f32);
        }
        f
    }

    fn cfft(&self, re: &mut [f32; HALF], im: &mut [f32; HALF], inv: bool) {
        for i in 0..HALF {
            let j = self.rev[i] as usize;
            if j > i {
                re.swap(i, j);
                im.swap(i, j);
            }
        }
        let mut len = 2;
        while len <= HALF {
            let step = HALF / len;
            for s in (0..HALF).step_by(len) {
                for k in 0..len / 2 {
                    let (wr, wi0) = self.tw[k * step];
                    let wi = if inv { -wi0 } else { wi0 };
                    let (a, b) = (s + k, s + k + len / 2);
                    let tr = re[b] * wr - im[b] * wi;
                    let ti = re[b] * wi + im[b] * wr;
                    re[b] = re[a] - tr;
                    im[b] = im[a] - ti;
                    re[a] += tr;
                    im[a] += ti;
                }
            }
            len <<= 1;
        }
    }

    fn rfft(&self, x: &[f32; NFFT], xr: &mut [f32; BINS], xi: &mut [f32; BINS]) {
        let (mut zr, mut zi) = ([0.0f32; HALF], [0.0f32; HALF]);
        for n in 0..HALF {
            zr[n] = x[2 * n];
            zi[n] = x[2 * n + 1];
        }
        self.cfft(&mut zr, &mut zi, false);
        for k in 0..=HALF {
            let (ar, ai) = (zr[k % HALF], zi[k % HALF]);
            let (br, bi) = (zr[(HALF - k) % HALF], -zi[(HALF - k) % HALF]);
            let (er, ei) = (0.5 * (ar + br), 0.5 * (ai + bi));
            let (dr, di) = (0.5 * (ar - br), 0.5 * (ai - bi));
            let (or_, oi) = (di, -dr);
            let (wr, wi) = self.rt[k];
            xr[k] = er + or_ * wr - oi * wi;
            xi[k] = ei + or_ * wi + oi * wr;
        }
    }

    fn irfft(&self, xr: &[f32; BINS], xi: &[f32; BINS], x: &mut [f32; NFFT]) {
        let (mut zr, mut zi) = ([0.0f32; HALF], [0.0f32; HALF]);
        for k in 0..HALF {
            let (ar, ai) = (xr[k], xi[k]);
            let (br, bi) = (xr[HALF - k], -xi[HALF - k]);
            let (er, ei) = (0.5 * (ar + br), 0.5 * (ai + bi));
            let (dr, di) = (0.5 * (ar - br), 0.5 * (ai - bi));
            let (wr, wi) = (self.rt[k].0, -self.rt[k].1);
            let (or_, oi) = (dr * wr - di * wi, dr * wi + di * wr);
            zr[k] = er - oi;
            zi[k] = ei + or_;
        }
        self.cfft(&mut zr, &mut zi, true);
        let s = 1.0 / HALF as f32;
        for n in 0..HALF {
            x[2 * n] = zr[n] * s;
            x[2 * n + 1] = zi[n] * s;
        }
    }
}


// ---- noise: counter-based, so either hart can draw any frame's phases ----
#[inline(always)]
fn noise_phase(i: u32) -> f32 {
    let mut h = i.wrapping_add(NOISE_SEED); // lowbias32
    h ^= h >> 16;
    h = h.wrapping_mul(0x7FEB_352D);
    h ^= h >> 15;
    h = h.wrapping_mul(0x846C_A68B);
    h ^= h >> 16;
    (h >> 8) as f32 * (core::f32::consts::TAU / 16_777_216.0)
}

// ---- per-frame work, shared by both harts: everything it reads is fixed for the chunk ----
struct Frames {
    fft: Fft,
    win: [f32; NFFT],
    len: usize, // source / output samples
    h2: usize,  // head hop
    t0: usize,  // chunk start (head frame)
    nf: usize,  // frames in the chunk
}
static mut FRAMES: Option<Frames> = None;

/// Source sample j of the line (reflect-padded at both ends), from the ring.
#[inline(always)]
fn src_at(src: &[f32; SRC_RING], j: isize, len: usize) -> f32 {
    let j = if j < 0 { -j } else if j >= len as isize { 2 * (len as isize - 1) - j } else { j } as usize;
    src[j % SRC_RING]
}

/// Head frame t0 + f of the chunk: source STFT, HN glue, irfft, window -> YB[f].
fn frame_work(fr: &Frames, f: usize) {
    let src = unsafe { &*core::ptr::addr_of!(SRC) };
    let hd = unsafe { &*core::ptr::addr_of!(HD) };
    let yb = unsafe { &mut (*core::ptr::addr_of_mut!(YB))[f] };
    let (t, len, h2, win) = (fr.t0 + f, fr.len, fr.h2, &fr.win);
    let mut x = [0.0f32; NFFT];
    let base = (t * h2) as isize - HALF as isize;
    for (k, v) in x.iter_mut().enumerate() {
        *v = src_at(src, base + k as isize, len) * win[k];
    }
    let (mut sr, mut si) = ([0.0f32; BINS], [0.0f32; BINS]);
    fr.fft.rfft(&x, &mut sr, &mut si);
    let (mut yr, mut yi) = ([0.0f32; BINS], [0.0f32; BINS]);
    for b in 0..BINS {
        let m = exp_fast(hd[b][f].min(8.0));
        let (cr, ci) = (hd[BINS + b][f], hd[2 * BINS + b][f]);
        let nrm = fsqrt(cr * cr + ci * ci).max(1e-6);
        let a = 1.0 / (1.0 + exp_fast(-hd[3 * BINS + b][f]));
        let mag = fsqrt(sr[b] * sr[b] + si[b] * si[b]);
        let hh = ((1.0 - a) * (mag / (mag + 1.0))).clamp(1e-4, 1.0 - 1e-4);
        let (sh, sn) = (fsqrt(hh), fsqrt(1.0 - hh));
        let inv = 1.0 / mag.max(1e-6);
        let (pr, pi) = (sr[b] * inv, si[b] * inv);
        let (rr, ri) = (cr / nrm, ci / nrm);
        let (hr, hi) = (rr * pr - ri * pi, rr * pi + ri * pr);
        let (us, uc) = sincos_fast(noise_phase((t * BINS + b) as u32));
        yr[b] = m * (sh * hr + sn * uc);
        yi[b] = m * (sh * hi + sn * us);
    }
    fr.fft.irfft(&yr, &yi, yb);
    for n in 0..NFFT {
        yb[n] *= win[n];
    }
}

/// This hart's share of the chunk: frames f = hart, hart + 2, ...
fn frames_for(hart: usize) {
    let fr = unsafe { (*core::ptr::addr_of!(FRAMES)).as_ref().unwrap() };
    let mut f = hart;
    while f < fr.nf {
        frame_work(fr, f);
        f += 2;
    }
}

// ---- hart 1: one job per GO ----
const JOB_PROJ: u32 = 1;
const JOB_FRAMES: u32 = 2;
static GO: AtomicU32 = AtomicU32::new(0);
static JOB: AtomicU32 = AtomicU32::new(0);
static DONE: AtomicU32 = AtomicU32::new(0);

fn hart1() -> ! {
    let mut seen = 0;
    loop {
        let g = GO.load(Ordering::Acquire);
        if g != seen {
            seen = g;
            match JOB.load(Ordering::Acquire) {
                JOB_PROJ => proj_rows(SPLIT, OUT),
                JOB_FRAMES => frames_for(1),
                _ => {}
            }
            DONE.store(g, Ordering::Release);
        }
    }
}

fn both_harts(job: u32, mine: impl FnOnce()) {
    JOB.store(job, Ordering::Release);
    let g = GO.load(Ordering::Relaxed) + 1;
    GO.store(g, Ordering::Release);
    mine();
    while DONE.load(Ordering::Acquire) != g {}
}

// ---- the decoder's output in the AI SRAM ----
struct DecOut {
    dst: usize,   // output map, in 64-byte lines
    h: usize,     // folded rows of this line
    w: usize,     // frames per row
    halo: usize,
    zp: f32,
    inv_scale: f32,
    inv_out: [f32; CH], // 1 / out_scale[c]
    t: usize,           // decoder frames
    tag: [usize; 8], // the 8 cached frames live in DEC_CACHE
}

impl DecOut {
    /// Decoder frame i as f32 features, as tts_export dequantizes: ((q - zp) * (1 / scale)) * (1 / out_scale[c]).
    fn frame(&mut self, i: usize) -> &[f32; CH] {
        let slot = i % 8;
        let cache = unsafe { &mut *core::ptr::addr_of_mut!(DEC_CACHE) };
        if self.tag[slot] != i {
            let s = self.w - 2 * self.halo; // kpu.unfold_time: the row whose whole receptive field holds frame i
            let row = (if i < s + self.halo { 0 } else { (i - self.halo) / s }).min(self.h - 1);
            let col = i - row * s;
            let base = kpu::line_ptr(self.dst);
            for c in 0..CH {
                let q = unsafe { base.add(kpu::offset(c, row, col, self.h, self.w)).read_volatile() } as f32;
                cache[slot][c] = ((q - self.zp) * self.inv_scale) * self.inv_out[c];
            }
            self.tag[slot] = i;
        }
        &cache[slot]
    }

    /// up_frames at head frame t (x2: centres kept, midpoints the mean), channel c.
    fn up(&mut self, t: usize, c: usize) -> f32 {
        let i0 = (t / 2).min(self.t - 2);
        let a = if t / 2 > self.t - 2 { 1.0 } else if t % 2 == 1 { 0.5 } else { 0.0 };
        let x0 = self.frame(i0)[c];
        let x1 = self.frame(i0 + 1)[c];
        (1.0 - a) * x0 + a * x1
    }
}

#[derive(Default)]
struct Cyc {
    load: u64,
    kpu: u64,
    src: u64,
    up: u64,
    proj: u64,
    frames: u64,
    ola: u64,
    write: u64,
}

/// up_frames on a [T] f0e row at head frame t.
fn up_row(x: &[f32], t_dec: usize, t: usize) -> f32 {
    let i0 = (t / 2).min(t_dec - 2);
    let a = if t / 2 > t_dec - 2 { 1.0 } else if t % 2 == 1 { 0.5 } else { 0.0 };
    (1.0 - a) * x[i0] + a * x[i0 + 1]
}

/// Harmonic source state: per-sample F0 / voicing linear between head-frame centres, phase cumsum in f64.
struct Source {
    n: usize, // next sample to generate
    cum: f64,
}

impl Source {
    fn fill_to(&mut self, upto: usize, len: usize, h2: usize, t2: usize, sr: f64) {
        let src = unsafe { &mut *core::ptr::addr_of_mut!(SRC) };
        let (f0f, vf) = unsafe { (&*core::ptr::addr_of!(F0F), &*core::ptr::addr_of!(VF)) };
        let two_pi = 2.0 * core::f64::consts::PI;
        let (inv_h2, k_num, w_per_hz) = (1.0 / h2 as f64, 0.95 * sr / 2.0, two_pi / sr);
        while self.n < upto.min(len) {
            let n = self.n;
            let i0 = (n / h2).min(t2 - 2);
            let a = n as f64 * inv_h2 - i0 as f64;
            let f0 = (1.0 - a) * f0f[i0] + a * f0f[i0 + 1];
            let v = (1.0 - a) * vf[i0] + a * vf[i0 + 1];
            self.cum += w_per_hz * f0;
            let phi = self.cum - two_pi * libm::floor(self.cum / two_pi);
            let k = libm::floor(k_num / f0).max(1.0);
            let den = sin_f64(phi * 0.5);
            let e = if den.abs() > 1e-6 { sin_f64(k * phi * 0.5) * sin_f64((k + 1.0) * phi * 0.5) / den } else { 0.0 };
            src[n % SRC_RING] = (e * v) as f32;
            self.n += 1;
        }
    }
}

/// Renders one line whose decoder output is in the AI SRAM; streams int16 samples to `out`. Returns samples.
fn render_line(dec: &mut DecOut, dw: &[f32], dwb: &[f32], f0e: &[f32], hop: usize, sr: usize, cyc: &mut Cyc,
               out: &mut dyn FnMut(&[i16])) -> usize {
    let t_dec = dec.t;
    let t2 = 2 * (t_dec - 1) + 1;
    let h2 = hop / 2;
    let len = (t_dec - 1) * hop;
    assert!(t2 <= MAX_T2 && h2 * FB + NFFT <= ACC_N);
    let c0 = k210::cycles();
    let (f0f, vf) = unsafe { (&mut *core::ptr::addr_of_mut!(F0F), &mut *core::ptr::addr_of_mut!(VF)) };
    for t in 0..t2 {
        f0f[t] = libm::exp(up_row(&f0e[..t_dec], t_dec, t) as f64).max(50.0);
        vf[t] = 1.0 / (1.0 + libm::exp(-(up_row(&f0e[t_dec..2 * t_dec], t_dec, t) as f64)));
    }
    let mut source = Source { n: 0, cum: 0.0 };
    cyc.src += k210::cycles() - c0;
    let acc = unsafe { &mut *core::ptr::addr_of_mut!(ACC) };
    for v in acc.iter_mut() {
        *v = 0.0;
    }
    let mut acc_base = 0usize; // padded sample index of acc[0]
    let pcm = unsafe { &mut *core::ptr::addr_of_mut!(PCM) };
    let mut npcm = 0usize;
    let mut done = 0usize; // output samples finished
    let xt = unsafe { &mut *core::ptr::addr_of_mut!(XT) };
    let frames = unsafe { (*core::ptr::addr_of_mut!(FRAMES)).as_mut().unwrap() };
    frames.len = len;
    frames.h2 = h2;
    let win = frames.win;
    let u = unsafe { &mut *core::ptr::addr_of_mut!(UP) }; // up-sampled head inputs, frames t0 - 1 .. t0 + FB
    let mut t0 = 0;
    while t0 < t2 {
        let nf = FB.min(t2 - t0);
        // the source this chunk reads: up to its last frame's centre + HALF (reflected tail: the line's last samples)
        let ca = k210::cycles();
        let need = if t0 + nf >= t2 { len } else { (t0 + nf - 1) * h2 + HALF + 1 };
        source.fill_to(need, len, h2, t2, sr as f64);
        let cb = k210::cycles();
        // head inputs: up-sampled decoder frames, depthwise 3-tap with zero padding (head_ref order: ((a + b) + c) + bias)
        for k in 0..FB + 2 {
            let t = t0 as isize - 1 + k as isize;
            for c in 0..CH {
                u[k][c] = if t >= 0 && (t as usize) < t2 { dec.up(t as usize, c) } else { 0.0 };
            }
        }
        for f in 0..FB {
            for c in 0..CH {
                xt[c][f] = if f < nf { u[f][c] * dw[c * 3] + u[f + 1][c] * dw[c * 3 + 1] + u[f + 2][c] * dw[c * 3 + 2] + dwb[c] } else { 0.0 };
            }
        }
        let cc = k210::cycles();
        both_harts(JOB_PROJ, || proj_rows(0, SPLIT));
        let cd = k210::cycles();
        frames.t0 = t0;
        frames.nf = nf;
        both_harts(JOB_FRAMES, || frames_for(0));
        let ce = k210::cycles();
        // overlap-add, then release the samples no later frame touches (padded index < (t0 + nf) h2)
        let yb = unsafe { &*core::ptr::addr_of!(YB) };
        for f in 0..nf {
            let o = (t0 + f) * h2 - acc_base;
            for n in 0..NFFT {
                acc[o + n] += yb[f][n];
            }
        }
        let fin = if t0 + nf >= t2 { len + HALF } else { (t0 + nf) * h2 }; // padded samples final up to here
        let mut cw = 0u64;
        for p in acc_base..fin {
            if p >= HALF && p < HALF + len {
                let mut env = 0.0f32; // the summed squared window at p, exact at the edges
                let tlo = if p + 1 > NFFT { (p + 1 - NFFT + h2 - 1) / h2 } else { 0 };
                let thi = (p / h2).min(t2 - 1);
                for t in tlo..=thi {
                    let w = win[p - t * h2];
                    env += w * w;
                }
                let a = acc[p - acc_base];
                let y = if env > 1e-11 { a / env } else { a };
                pcm[npcm] = roundf(y.clamp(-1.0, 1.0) * 32767.0) as i16;
                npcm += 1;
                done += 1;
                if npcm == PCM_BUF {
                    let w0 = k210::cycles();
                    out(&pcm[..npcm]);
                    cw += k210::cycles() - w0;
                    npcm = 0;
                }
            }
        }
        let keep = acc_base + ACC_N - fin;
        acc.copy_within(fin - acc_base.., 0);
        for v in acc[keep.min(ACC_N)..].iter_mut() {
            *v = 0.0;
        }
        acc_base = fin;
        let cf = k210::cycles();
        cyc.src += cb - ca;
        cyc.up += cc - cb;
        cyc.proj += cd - cc;
        cyc.frames += ce - cd;
        cyc.ola += cf - ce - cw;
        cyc.write += cw;
        t0 += FB;
    }
    if npcm > 0 {
        let w0 = k210::cycles();
        out(&pcm[..npcm]);
        cyc.write += k210::cycles() - w0;
    }
    done
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    let hz = kpu::init();
    k210::dmac::init();
    let cpu = sysctl::cpu_hz();
    println!("\nttsrun: decoder (KPU) + spectral head (CPU, both harts), cpu {} MHz, kpu {} MHz", cpu / 1_000_000, hz / 1_000_000);
    k210_rt::start_hart1(hart1);
    let (vm, _) = match dock::sd() {
        Ok(v) => v,
        Err(e) => {
            println!("SD init failed: {e:?}");
            k210::idle()
        }
    };
    let vol = vm.open_volume(VolumeIdx(0)).expect("volume");
    let root = vol.open_root_dir().expect("root");
    let dir = root.open_dir(SD_DIR).expect("/TTS (push it with sdsync)");
    let mut rd = dock::sd::FastReader::new(&vm).expect("fast reader");
    let small = unsafe { &mut (*core::ptr::addr_of_mut!(SMALL)).0 };
    let c0 = k210::cycles();
    // decoder chain: header + layer words, then the blob straight to its 256-aligned home through the uncached alias
    let e = dir.find_directory_entry("DEC.KPN").expect("DEC.KPN");
    rd.read(&e, 0, &mut small[..40]).expect("read DEC.KPN");
    assert_eq!(&small[..4], b"KPN2");
    let f = |b: &[u8], i: usize| u32_at(b, 4 + 4 * i);
    let (n_layers, blob_len, src, dst, c_in, c_out, h_max, wid) =
        (f(small, 0), f(small, 2), f(small, 3), f(small, 4), f(small, 5), f(small, 6), f(small, 7), f(small, 8));
    assert!(n_layers <= MAX_LAYERS && c_out == CH);
    rd.read(&e, 40, &mut small[..n_layers * 96]).expect("read layers");
    let mut layers = [[0u64; 12]; MAX_LAYERS];
    for (l, words) in layers[..n_layers].iter_mut().enumerate() {
        for (k, w) in words.iter_mut().enumerate() {
            *w = u64::from_le_bytes(small[(l * 12 + k) * 8..][..8].try_into().unwrap());
        }
    }
    let blob_buf = unsafe { &mut (*core::ptr::addr_of_mut!(BLOB)).0 };
    assert!(blob_len <= blob_buf.len());
    let bp = k210::dmac::uncached(blob_buf.as_mut_ptr());
    let blob_u = unsafe { core::slice::from_raw_parts_mut(bp, blob_len) };
    rd.read(&e, (40 + n_layers * 96) as u32, blob_u).expect("read blob");
    let blob = kpu::bus_addr(bp);
    // output dequantization
    let e = dir.find_directory_entry("DECQ.BIN").expect("DECQ.BIN");
    let n = rd.read(&e, 0, &mut small[..e.size as usize]).expect("read DECQ");
    assert_eq!(u32_at(small, 0), 0x51434544, "DECQ magic");
    let (w, halo) = (u32_at(small, 4), u32_at(small, 8));
    assert!(w == wid && u32_at(small, 12) == c_in && u32_at(small, 16) == CH);
    let scale = f32::from_le_bytes(small[20..24].try_into().unwrap());
    let zp = u32_at(small, 24) as f32;
    let mut inv_out = [0.0f32; CH];
    for (c, v) in inv_out.iter_mut().enumerate() {
        *v = 1.0 / f32::from_le_bytes(small[28 + 4 * c..][..4].try_into().unwrap());
    }
    let _ = n;
    // head
    let hw = unsafe { &mut (*core::ptr::addr_of_mut!(HEADW)).0 };
    let e = dir.find_directory_entry("HEADW.BIN").expect("HEADW.BIN");
    rd.read(&e, 0, &mut hw[..e.size as usize]).expect("read HEADW");
    assert_eq!(u32_at(hw, 0), 0x44414548, "HEAD magic");
    assert!(u32_at(hw, 4) == CH && u32_at(hw, 8) == BINS && u32_at(hw, 12) == 2, "built for ch {CH}, bins {BINS}, up 2");
    let wo = 16 + CH * 16;
    let wbytes = (OUT * CH + OUT) * 4;
    let wa = (wo + 63) / 64 * 64; // projection rows on cache lines
    hw.copy_within(wo..wo + wbytes, wa);
    let hw: &'static [u8] = hw;
    let dw = f32s(hw, 16, CH * 3);
    let dwb = f32s(hw, 16 + CH * 12, CH);
    unsafe { *core::ptr::addr_of_mut!(WEIGHTS) = Some(Weights { w: f32s(hw, wa, OUT * CH), b: f32s(hw, wa + OUT * CH * 4, OUT) }) };
    let ms = (k210::cycles() - c0) * 1000 / cpu as u64;
    println!("loaded: decoder {n_layers} layers, blob {blob_len} B, {c_in} -> {c_out} ch, compiled {h_max} x {wid}, halo {halo}; head; {ms} ms");
    let mut win = [0.0f32; NFFT];
    for (k, w) in win.iter_mut().enumerate() {
        *w = (0.5 - 0.5 * libm::cos(2.0 * core::f64::consts::PI * k as f64 / NFFT as f64)) as f32;
    }
    unsafe { *core::ptr::addr_of_mut!(FRAMES) = Some(Frames { fft: Fft::new(), win, len: 0, h2: 0, t0: 0, nf: 0 }) };
    let mut name = *b"LINE0.BIN";
    for i in 0..10u8 {
        name[4] = b'0' + i;
        let nm = core::str::from_utf8(&name).unwrap();
        let Ok(e) = dir.find_directory_entry(nm) else { break };
        let mut cyc = Cyc::default();
        let l0 = k210::cycles();
        rd.read(&e, 0, &mut small[..24]).expect("read LINE header");
        assert_eq!(u32_at(small, 0), 0x324E494C, "LIN2 magic");
        let (t, hop, sr, h, map_bytes) = (u32_at(small, 4), u32_at(small, 8), u32_at(small, 12), u32_at(small, 16), u32_at(small, 20));
        assert!(t <= MAX_T && h <= h_max && map_bytes == kpu::map_lines(c_in, h, wid) * 64);
        let f0e = unsafe { &mut *core::ptr::addr_of_mut!(F0E) };
        let f0b = unsafe { core::slice::from_raw_parts_mut(f0e.as_mut_ptr() as *mut u8, 3 * t * 4) };
        rd.read(&e, 24, f0b).expect("read f0e");
        // the input map straight into the AI SRAM (uncached alias)
        let ai = unsafe { core::slice::from_raw_parts_mut(kpu::line_ptr(src), map_bytes) };
        rd.read(&e, (24 + 3 * t * 4) as u32, ai).expect("read input map");
        let l1 = k210::cycles();
        let mut lh = [[0u64; 12]; MAX_LAYERS];
        for (d, l) in lh.iter_mut().zip(layers[..n_layers].iter()) {
            *d = kpu::with_height(l, h);
        }
        kpu::run_chain(&lh[..n_layers], blob, 2_000_000).expect("KPU timeout");
        let l2 = k210::cycles();
        cyc.load = l1 - l0;
        cyc.kpu = l2 - l1;
        let mut dec = DecOut { dst, h, w: wid, halo, zp, inv_scale: 1.0 / scale, inv_out, t, tag: [usize::MAX; 8] };
        let mut on = *b"OUT0.RAW";
        on[3] = b'0' + i;
        let onm = core::str::from_utf8(&on).unwrap();
        let file = dir.open_file_in_dir(onm, Mode::ReadWriteCreateOrTruncate).expect("create OUT");
        let mut write_ok = true;
        let len = render_line(&mut dec, dw, dwb, &f0e[..3 * t], hop, sr, &mut cyc, &mut |s: &[i16]| {
            let b = unsafe { core::slice::from_raw_parts(s.as_ptr() as *const u8, s.len() * 2) };
            write_ok &= file.write(b).is_ok();
        });
        drop(file);
        let secs = len as f64 / sr as f64;
        let pct = |c: u64| c as f64 / cpu as f64 / secs * 100.0;
        let compute = cyc.kpu + cyc.src + cyc.up + cyc.proj + cyc.frames + cyc.ola;
        println!(
            "{nm}: {secs:.2} s audio, {:.0}% of real time (without SD) = kpu {:.1}% + src {:.1}% + up {:.1}% + proj {:.1}% + frames {:.1}% + ola {:.1}% | SD: load {:.1}%, write {:.1}% -> /{SD_DIR}/{onm}{}",
            pct(compute), pct(cyc.kpu), pct(cyc.src), pct(cyc.up), pct(cyc.proj), pct(cyc.frames), pct(cyc.ola), pct(cyc.load), pct(cyc.write),
            if write_ok { "" } else { " (WRITE FAILED)" }
        );
    }
    println!("stack used {} / {} bytes, guards intact {} / {}", k210_rt::stack_used(0), k210_rt::stack_used(1),
             k210_rt::stack_guard_intact(0), k210_rt::stack_guard_intact(1));
    println!("ttsrun done");
    k210::idle()
}

#[no_mangle]
fn trap_handler(mcause: usize, mepc: usize, mtval: usize) -> ! {
    println!("TRAP hart {} mcause {mcause:#x} mepc {mepc:#x} mtval {mtval:#x}", k210_rt::hart_id());
    k210::idle()
}

#[panic_handler]
fn panic(info: &core::panic::PanicInfo) -> ! {
    println!("PANIC {info}");
    k210::idle()
}
