//! The TTS student's spectral head on the board, checked against PyTorch: glados-tts tools/k210/head_export.py writes
//! the head weights and test lines to /HEAD on the SD card (decoder features, F0 input, noise phases, reference audio);
//! this renders each line as tools/k210/head_ref.py does (the port target) and writes /HEAD/OUTn.RAW (int16) for
//! `head_ref.py EXPORT_DIR PULLED_DIR` to compare. Per line: harmonic source (f64 phase, as harmonic_source; exp and
//! sigmoid once per head frame), then in chunks of 8 head frames the x2 frame up-sampling + depthwise 3-tap, the
//! 384 -> 4 x 257 projection split over both harts (2 rows x 8 frames kernel), and the per-frame work (reflect-padded
//! source STFT, HN glue, irfft, window) split over both harts too, hart 0 overlap-adding; finally the division by the
//! summed squared window. Fast exp / sin / cos polynomials (~1e-7 in f32), hardware fsqrt. Build for the lp64f target
//! (README): the K210 FPU doesn't NaN-box.
#![no_std]
#![no_main]

use core::sync::atomic::{AtomicU32, Ordering};
use embedded_sdmmc::{Mode, VolumeIdx};
use k210::{println, sysctl};
use k210_rt as _;

const NFFT: usize = 512;
const HALF: usize = NFFT / 2;
const BINS: usize = 257;
const CH: usize = 384;
const OUT: usize = 4 * BINS;
const SPLIT: usize = OUT / 2 / 2 * 2; // hart 0 rows 0..SPLIT, hart 1 SPLIT..OUT (even counts)
const FB: usize = 8; // head frames per chunk (projection pass)
const SD_DIR: &str = "HEAD";
const MAX_T2: usize = 1400;

#[repr(C, align(64))]
struct Bytes<const N: usize>([u8; N]);
static mut HEADW: Bytes<{ 1600 << 10 }> = Bytes([0; 1600 << 10]);
static mut LINE: Bytes<{ 2400 << 10 }> = Bytes([0; 2400 << 10]);
const MAX_L: usize = 150_000;
static mut SRC: [f32; MAX_L] = [0.0; MAX_L]; // harmonic source e[n]
static mut ACC: [f32; MAX_L + NFFT] = [0.0; MAX_L + NFFT]; // overlap-add, centre-padded
static mut PCM: [i16; MAX_L] = [0; MAX_L];
static mut XT: [[f32; FB]; CH] = [[0.0; FB]; CH]; // the chunk's head inputs, interleaved by frame
static mut HD: [[f32; FB]; OUT] = [[0.0; FB]; OUT]; // projection outputs
static mut YB: [[f32; NFFT]; FB] = [[0.0; NFFT]; FB]; // the chunk's windowed irfft frames
static mut F0F: [f64; MAX_T2] = [0.0; MAX_T2]; // per head frame: max(exp(log F0), 50)
static mut VF: [f64; MAX_T2] = [0.0; MAX_T2]; // per head frame: sigmoid(voicing logit)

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

// ---- per-frame work, shared by both harts: everything it reads is fixed for the chunk ----
struct Frames {
    fft: Fft,
    win: [f32; NFFT],
    len: usize,           // source / output samples
    h2: usize,            // head hop
    ph: &'static [f32],   // noise phases [T2][BINS]
    t0: usize,            // chunk start (head frame)
    nf: usize,            // frames in the chunk
}
static mut FRAMES: Option<Frames> = None;

/// Head frame t0 + f of the chunk: source STFT, HN glue, irfft, window -> YB[f].
fn frame_work(fr: &Frames, f: usize) {
    let src = unsafe { &*core::ptr::addr_of!(SRC) };
    let hd = unsafe { &*core::ptr::addr_of!(HD) };
    let yb = unsafe { &mut (*core::ptr::addr_of_mut!(YB))[f] };
    let (t, len, h2, win) = (fr.t0 + f, fr.len, fr.h2, &fr.win);
    let mut x = [0.0f32; NFFT];
    let base = (t * h2) as isize - HALF as isize;
    for (k, v) in x.iter_mut().enumerate() {
        let j = base + k as isize; // reflect-padded at both ends
        let j = if j < 0 { -j } else if j >= len as isize { 2 * (len as isize - 1) - j } else { j } as usize;
        *v = src[j] * win[k];
    }
    let (mut sr, mut si) = ([0.0f32; BINS], [0.0f32; BINS]);
    fr.fft.rfft(&x, &mut sr, &mut si);
    let ph = &fr.ph[t * BINS..(t + 1) * BINS];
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
        let (us, uc) = sincos_fast(ph[b]);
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

/// Run `job` on hart 1 while hart 0 does `mine`, then wait for hart 1.
fn both_harts(job: u32, mine: impl FnOnce()) {
    JOB.store(job, Ordering::Release);
    let g = GO.load(Ordering::Relaxed) + 1;
    GO.store(g, Ordering::Release);
    mine();
    while DONE.load(Ordering::Acquire) != g {}
}

// ---- one line ----
struct Line<'a> {
    t: usize,
    hop: usize,
    sr: usize,
    feats: &'a [f32], // [T][CH]
    f0e: &'a [f32],   // [3][T]
    ph: &'a [f32],    // [T2][BINS]
    reference: &'a [u8],
}

fn parse_line(b: &[u8]) -> Line<'_> {
    assert_eq!(u32_at(b, 0), 0x454E494C, "LINE magic");
    let (t, hop, sr) = (u32_at(b, 4), u32_at(b, 8), u32_at(b, 12));
    let t2 = 2 * (t - 1) + 1;
    let mut o = 16;
    let feats = f32s(b, o, t * CH); o += t * CH * 4;
    let f0e = f32s(b, o, 3 * t); o += 3 * t * 4;
    let ph = f32s(b, o, t2 * BINS); o += t2 * BINS * 4;
    Line { t, hop, sr, feats, f0e, ph, reference: &b[o..o + (t - 1) * hop * 2] }
}

#[derive(Default)]
struct Cyc {
    src: u64,
    up: u64,
    proj: u64,
    frames: u64,
    ola: u64,
}

/// up_frames for a [T][C] sequence at head frame t (x2: centres kept, midpoints the mean), element c.
#[inline(always)]
fn up_at(x: &[f32], stride: usize, t_dec: usize, t: usize, c: usize) -> f32 {
    let i0 = (t / 2).min(t_dec - 2);
    let a = if t / 2 > t_dec - 2 { 1.0 } else if t % 2 == 1 { 0.5 } else { 0.0 };
    (1.0 - a) * x[i0 * stride + c] + a * x[(i0 + 1) * stride + c]
}

fn render(win: &[f32; NFFT], dw: &[f32], dwb: &[f32], ln: &Line<'static>, cyc: &mut Cyc) -> usize {
    let (t_dec, hop, sr) = (ln.t, ln.hop, ln.sr as f64);
    let t2 = 2 * (t_dec - 1) + 1;
    let h2 = hop / 2;
    let len = (t_dec - 1) * hop;
    assert!(len <= MAX_L && t2 <= MAX_T2);
    let src = unsafe { &mut *core::ptr::addr_of_mut!(SRC) };
    let acc = unsafe { &mut *core::ptr::addr_of_mut!(ACC) };
    // harmonic source: exp / sigmoid once per head frame, per-sample lerp, phase cumsum in f64
    let c0 = k210::cycles();
    let (f0f, vf) = unsafe { (&mut *core::ptr::addr_of_mut!(F0F), &mut *core::ptr::addr_of_mut!(VF)) };
    for t in 0..t2 {
        let l = up_at(&ln.f0e[..t_dec], 1, t_dec, t, 0) as f64;
        let v = up_at(&ln.f0e[t_dec..2 * t_dec], 1, t_dec, t, 0) as f64;
        f0f[t] = libm::exp(l).max(50.0);
        vf[t] = 1.0 / (1.0 + libm::exp(-v));
    }
    let two_pi = 2.0 * core::f64::consts::PI;
    let (inv_h2, k_num, w_per_hz) = (1.0 / h2 as f64, 0.95 * sr / 2.0, two_pi / sr);
    let mut cum = 0.0f64;
    for n in 0..len {
        let tp = n as f64 * inv_h2;
        let i0 = (n / h2).min(t2 - 2);
        let a = tp - i0 as f64;
        let f0 = (1.0 - a) * f0f[i0] + a * f0f[i0 + 1];
        let v = (1.0 - a) * vf[i0] + a * vf[i0 + 1];
        cum += w_per_hz * f0;
        let phi = cum - two_pi * libm::floor(cum / two_pi);
        let k = libm::floor(k_num / f0).max(1.0);
        let den = sin_f64(phi * 0.5);
        let e = if den.abs() > 1e-6 { sin_f64(k * phi * 0.5) * sin_f64((k + 1.0) * phi * 0.5) / den } else { 0.0 };
        src[n] = (e * v) as f32;
    }
    for v in acc[..len + NFFT].iter_mut() {
        *v = 0.0;
    }
    let c1 = k210::cycles();
    cyc.src += c1 - c0;
    let xt = unsafe { &mut *core::ptr::addr_of_mut!(XT) };
    let frames = unsafe { (*core::ptr::addr_of_mut!(FRAMES)).as_mut().unwrap() };
    frames.len = len;
    frames.h2 = h2;
    frames.ph = ln.ph;
    let mut t0 = 0;
    while t0 < t2 {
        let nf = FB.min(t2 - t0);
        // head inputs: up-sampled features, depthwise 3-tap with zero padding (head_ref order: ((a + b) + c) + bias)
        let ca = k210::cycles();
        for f in 0..FB {
            let t = t0 + f;
            for c in 0..CH {
                xt[c][f] = if f < nf {
                    let um = if t >= 1 { up_at(ln.feats, CH, t_dec, t - 1, c) } else { 0.0 };
                    let u0 = up_at(ln.feats, CH, t_dec, t, c);
                    let up = if t + 1 < t2 { up_at(ln.feats, CH, t_dec, t + 1, c) } else { 0.0 };
                    um * dw[c * 3] + u0 * dw[c * 3 + 1] + up * dw[c * 3 + 2] + dwb[c]
                } else {
                    0.0
                };
            }
        }
        let cb = k210::cycles();
        both_harts(JOB_PROJ, || proj_rows(0, SPLIT));
        let cc = k210::cycles();
        frames.t0 = t0;
        frames.nf = nf;
        both_harts(JOB_FRAMES, || frames_for(0));
        let cd = k210::cycles();
        let yb = unsafe { &*core::ptr::addr_of!(YB) };
        for f in 0..nf {
            let a = &mut acc[(t0 + f) * h2..(t0 + f) * h2 + NFFT];
            for n in 0..NFFT {
                a[n] += yb[f][n];
            }
        }
        let ce = k210::cycles();
        cyc.up += cb - ca;
        cyc.proj += cc - cb;
        cyc.frames += cd - cc;
        cyc.ola += ce - cd;
        t0 += FB;
    }
    // divide by the summed squared window (exact at the edges), drop the centre padding, int16 as torch
    let c2 = k210::cycles();
    let pcm = unsafe { &mut *core::ptr::addr_of_mut!(PCM) };
    for n in 0..len {
        let p = n + HALF; // index into the centre-padded accumulator
        let mut env = 0.0f32;
        let tlo = if p + 1 > NFFT { (p + 1 - NFFT + h2 - 1) / h2 } else { 0 };
        let thi = (p / h2).min(t2 - 1);
        for t in tlo..=thi {
            let w = win[p - t * h2];
            env += w * w;
        }
        let y = if env > 1e-11 { acc[p] / env } else { acc[p] };
        pcm[n] = roundf(y.clamp(-1.0, 1.0) * 32767.0) as i16;
    }
    cyc.ola += k210::cycles() - c2;
    len
}

fn snr_vs_reference(pcm: &[i16], reference: &[u8]) -> f64 {
    let (mut s, mut e) = (0.0f64, 0.0f64);
    for (i, &p) in pcm.iter().enumerate() {
        let r = i16::from_le_bytes([reference[2 * i], reference[2 * i + 1]]) as f64;
        s += r * r;
        e += (r - p as f64) * (r - p as f64);
    }
    10.0 * libm::log10(s / e.max(1e-9))
}

/// Max error of the fast maths against libm over their ranges here.
fn check_fast_maths() {
    let (mut es, mut ee, mut e64) = (0.0f32, 0.0f32, 0.0f64);
    for i in 0..20_000 {
        let x = i as f32 * (2.0 * core::f32::consts::PI / 20_000.0);
        let (s, c) = sincos_fast(x);
        es = es.max((s - libm::sinf(x)).abs()).max((c - libm::cosf(x)).abs());
        let y = -30.0 + i as f32 * (38.0 / 20_000.0);
        ee = ee.max(((exp_fast(y) - libm::expf(y)) / libm::expf(y)).abs());
        let z = i as f64 * 0.037;
        e64 = e64.max((sin_f64(z) - libm::sin(z)).abs());
    }
    println!("fast maths vs libm: sincos {es:.1e}, exp (rel) {ee:.1e}, sin f64 (to 740) {e64:.1e}");
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    let hz = sysctl::cpu_hz();
    println!("\nheadrun: spectral head on the board vs PyTorch, cpu {} MHz", hz / 1_000_000);
    check_fast_maths();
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
    let dir = root.open_dir(SD_DIR).expect("/HEAD (push it with sdsync)");
    let mut rd = dock::sd::FastReader::new(&vm).expect("fast reader");
    let hw = unsafe { &mut (*core::ptr::addr_of_mut!(HEADW)).0 };
    let e = dir.find_directory_entry("HEADW.BIN").expect("HEADW.BIN");
    let n = rd.read(&e, 0, &mut hw[..e.size as usize]).expect("read HEADW");
    assert_eq!(u32_at(hw, 0), 0x44414548, "HEAD magic");
    let (ch, bins, up) = (u32_at(hw, 4), u32_at(hw, 8), u32_at(hw, 12));
    assert!(ch == CH && bins == BINS && up == 2, "built for ch {CH}, bins {BINS}, up 2");
    // move the projection (weights + bias) to a 64-byte boundary: its 1536-byte rows then start on cache lines
    let wo = 16 + CH * 16;
    let wbytes = (OUT * CH + OUT) * 4;
    let wa = (wo + 63) / 64 * 64;
    assert!(wa + wbytes <= hw.len());
    hw.copy_within(wo..wo + wbytes, wa);
    let hw: &'static [u8] = hw;
    let dw = f32s(hw, 16, CH * 3);
    let dwb = f32s(hw, 16 + CH * 12, CH);
    unsafe { *core::ptr::addr_of_mut!(WEIGHTS) = Some(Weights { w: f32s(hw, wa, OUT * CH), b: f32s(hw, wa + OUT * CH * 4, OUT) }) };
    println!("HEADW.BIN: {n} bytes, projection at +{wa}");
    let mut win = [0.0f32; NFFT];
    for (k, w) in win.iter_mut().enumerate() {
        *w = (0.5 - 0.5 * libm::cos(2.0 * core::f64::consts::PI * k as f64 / NFFT as f64)) as f32;
    }
    unsafe { *core::ptr::addr_of_mut!(FRAMES) = Some(Frames { fft: Fft::new(), win, len: 0, h2: 0, ph: &[], t0: 0, nf: 0 }) };
    let mut name = *b"LINE0.BIN";
    for i in 0..10u8 {
        name[4] = b'0' + i;
        let nm = core::str::from_utf8(&name).unwrap();
        let Ok(e) = dir.find_directory_entry(nm) else { break };
        let lb = unsafe { &mut (*core::ptr::addr_of_mut!(LINE)).0 };
        let n = rd.read(&e, 0, &mut lb[..e.size as usize]).expect("read LINE");
        let lb: &'static [u8] = &lb[..n];
        let ln = parse_line(lb);
        let mut cyc = Cyc::default();
        let c0 = k210::cycles();
        let len = render(&win, dw, dwb, &ln, &mut cyc);
        let total = k210::cycles() - c0;
        let pcm: &[i16] = unsafe { &(&*core::ptr::addr_of!(PCM))[..len] };
        let snr = snr_vs_reference(pcm, ln.reference);
        let secs = len as f64 / ln.sr as f64;
        let pct = |c: u64| c as f64 / hz as f64 / secs * 100.0;
        println!(
            "{nm}: {:.2} s audio, SNR vs PyTorch {snr:.1} dB | {:.0}% of real time = src {:.1}% + up {:.1}% + proj {:.1}% + frames {:.1}% (both harts) + ola/out {:.1}%",
            secs, pct(total), pct(cyc.src), pct(cyc.up), pct(cyc.proj), pct(cyc.frames), pct(cyc.ola)
        );
        let mut on = *b"OUT0.RAW";
        on[3] = b'0' + i;
        let bytes = unsafe { core::slice::from_raw_parts(pcm.as_ptr() as *const u8, len * 2) };
        match dir.open_file_in_dir(core::str::from_utf8(&on).unwrap(), Mode::ReadWriteCreateOrTruncate) {
            Ok(f) => {
                let ok = f.write(bytes).is_ok();
                drop(f);
                println!("  wrote /{SD_DIR}/{} ({} bytes{})", core::str::from_utf8(&on).unwrap(), bytes.len(), if ok { "" } else { ", WRITE FAILED" });
            }
            Err(e) => println!("  could not create OUT file: {e:?}"),
        }
    }
    println!("stack used {} / {} bytes, guards intact {} / {}", k210_rt::stack_used(0), k210_rt::stack_used(1),
             k210_rt::stack_guard_intact(0), k210_rt::stack_guard_intact(1));
    println!("headrun done");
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
