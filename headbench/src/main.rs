//! What the student's spectral head costs on the CPU, per second of 24 kHz audio, at iSTFT hop 256 (one head frame per
//! decoder frame, 50% overlap) and hop 128 (glados-tts `--head-up 2`, 75% overlap). Per head frame, in f32 on hart 0:
//! the 384 -> 4 x 257 projection (random weights of the real shape), the harmonic source (3 sines per sample), its
//! 512-point STFT, the harmonic-plus-noise glue per bin, the inverse STFT and overlap-add. Stages are timed apart
//! with mcycle. First a round trip through the real FFT pair checks the maths.
#![no_std]
#![no_main]

use core::f32::consts::PI;
use k210::{println, sysctl};
use k210_rt as _;
use libm::{cosf, expf, sinf, sqrtf};

const CH: usize = 384;
const BINS: usize = 257;
const OUT: usize = 4 * BINS;
const NFFT: usize = 512;
const HALF: usize = NFFT / 2;
const SR: f32 = 24000.0;

static mut W: [f32; OUT * CH] = [0.0; OUT * CH]; // 1.58 MB, row-major [out][ch]
static mut BIAS: [f32; OUT] = [0.0; OUT];

struct Fft {
    tw: [(f32, f32); HALF / 2], // 256-point complex FFT twiddles e^{-2 pi i k / 256}
    rev: [u16; HALF],
    rt: [(f32, f32); HALF + 1], // real-FFT post-twiddles e^{-2 pi i k / 512}
}

impl Fft {
    fn new() -> Self {
        let mut f = Fft { tw: [(0.0, 0.0); HALF / 2], rev: [0; HALF], rt: [(0.0, 0.0); HALF + 1] };
        for k in 0..HALF / 2 {
            let a = -2.0 * PI * k as f32 / HALF as f32;
            f.tw[k] = (cosf(a), sinf(a));
        }
        let bits = HALF.trailing_zeros();
        for i in 0..HALF {
            f.rev[i] = ((i as u32).reverse_bits() >> (32 - bits)) as u16;
        }
        for k in 0..=HALF {
            let a = -2.0 * PI * k as f32 / NFFT as f32;
            f.rt[k] = (cosf(a), sinf(a));
        }
        f
    }

    /// In-place 256-point complex FFT; inverse = conjugate twiddles (unscaled).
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

    /// Real 512-point FFT through one 256-point complex FFT: x -> X[0..=256].
    fn rfft(&self, x: &[f32; NFFT], xr: &mut [f32; BINS], xi: &mut [f32; BINS]) {
        let (mut zr, mut zi) = ([0.0f32; HALF], [0.0f32; HALF]);
        for n in 0..HALF {
            zr[n] = x[2 * n];
            zi[n] = x[2 * n + 1];
        }
        self.cfft(&mut zr, &mut zi, false);
        for k in 0..=HALF {
            let (ar, ai) = (zr[k % HALF], zi[k % HALF]);
            let (br, bi) = (zr[(HALF - k) % HALF], -zi[(HALF - k) % HALF]); // conj Z[N/2 - k]
            let (er, ei) = (0.5 * (ar + br), 0.5 * (ai + bi));
            let (dr, di) = (0.5 * (ar - br), 0.5 * (ai - bi)); // (Z - conj Z') / 2
            let (or_, oi) = (di, -dr); // divided by i
            let (wr, wi) = self.rt[k];
            xr[k] = er + or_ * wr - oi * wi;
            xi[k] = ei + or_ * wi + oi * wr;
        }
    }

    /// Inverse of rfft: X[0..=256] -> x[512] (scaled 1/512, like numpy irfft).
    fn irfft(&self, xr: &[f32; BINS], xi: &[f32; BINS], x: &mut [f32; NFFT]) {
        let (mut zr, mut zi) = ([0.0f32; HALF], [0.0f32; HALF]);
        for k in 0..HALF {
            let (ar, ai) = (xr[k], xi[k]);
            let (br, bi) = (xr[HALF - k], -xi[HALF - k]); // conj X[N/2 - k]
            let (er, ei) = (0.5 * (ar + br), 0.5 * (ai + bi));
            let (dr, di) = (0.5 * (ar - br), 0.5 * (ai - bi));
            let (wr, wi) = (self.rt[k].0, -self.rt[k].1); // e^{+2 pi i k / 512}
            let (or_, oi) = (dr * wr - di * wi, dr * wi + di * wr);
            zr[k] = er - oi; // Fe + i Fo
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

struct Rng(u32);
impl Rng {
    fn next(&mut self) -> u32 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 17;
        self.0 ^= self.0 << 5;
        self.0
    }
    fn unit(&mut self) -> f32 {
        (self.next() >> 8) as f32 / (1u32 << 24) as f32 * 2.0 - 1.0
    }
}

#[derive(Default, Clone, Copy)]
struct Times {
    proj: u64,
    src: u64,
    stft: u64,
    glue: u64,
    istft: u64,
}

struct State {
    win: [f32; NFFT],
    srcbuf: [f32; NFFT], // last NFFT source samples
    ola: [f32; NFFT],
    phase: f32,
    cos_t: [f32; 1024],
    sin_t: [f32; 1024],
    rng: Rng,
}

/// One head frame at `hop`; `x` is the decoder feature vector. Returns a checksum of the samples it finished.
fn frame(f: &Fft, st: &mut State, x: &[f32; CH], hop: usize, f0: f32, t: &mut Times) -> f32 {
    let w = unsafe { &*core::ptr::addr_of!(W) };
    let bias = unsafe { &*core::ptr::addr_of!(BIAS) };
    let mut h = [0.0f32; OUT];
    let c0 = k210::cycles();
    for o in 0..OUT {
        let row = &w[o * CH..o * CH + CH];
        let mut acc = bias[o];
        for c in 0..CH {
            acc += row[c] * x[c];
        }
        h[o] = acc;
    }
    let c1 = k210::cycles();
    // harmonic source: band-limited sum of all harmonics below 0.95 Nyquist, closed form (3 sines / sample)
    st.srcbuf.copy_within(hop.., 0);
    let k = libm::floorf(0.95 * SR / 2.0 / f0).max(1.0);
    for n in NFFT - hop..NFFT {
        st.phase += 2.0 * PI * f0 / SR;
        if st.phase > 2.0 * PI {
            st.phase -= 2.0 * PI;
        }
        let den = sinf(st.phase / 2.0);
        st.srcbuf[n] = if den.abs() > 1e-6 { sinf(k * st.phase / 2.0) * sinf((k + 1.0) * st.phase / 2.0) / den } else { 0.0 };
    }
    let c2 = k210::cycles();
    let mut fr = [0.0f32; NFFT];
    for n in 0..NFFT {
        fr[n] = st.srcbuf[n] * st.win[n];
    }
    let (mut sr, mut si) = ([0.0f32; BINS], [0.0f32; BINS]);
    f.rfft(&fr, &mut sr, &mut si);
    let c3 = k210::cycles();
    // Y = M (sqrt(h) r S/|S| + sqrt(1 - h) u)
    let (mut yr, mut yi) = ([0.0f32; BINS], [0.0f32; BINS]);
    for b in 0..BINS {
        let m = expf(h[b].min(8.0));
        let (cr, ci) = (h[BINS + b], h[2 * BINS + b]);
        let rn = 1.0 / sqrtf(cr * cr + ci * ci).max(1e-6);
        let a = 1.0 / (1.0 + expf(-h[3 * BINS + b]));
        let mag = sqrtf(sr[b] * sr[b] + si[b] * si[b]);
        let hh = ((1.0 - a) * mag / (mag + 1.0)).clamp(1e-4, 1.0 - 1e-4);
        let (sh, sn) = (sqrtf(hh), sqrtf(1.0 - hh));
        let inv = 1.0 / mag.max(1e-6);
        let (pr, pi) = (sr[b] * inv, si[b] * inv); // S / |S|
        let (rr, ri) = (cr * rn, ci * rn);
        let (hr, hi) = (rr * pr - ri * pi, rr * pi + ri * pr);
        let j = (st.rng.next() >> 22) as usize; // random unit phasor from a table
        yr[b] = m * (sh * hr + sn * st.cos_t[j]);
        yi[b] = m * (sh * hi + sn * st.sin_t[j]);
    }
    let c4 = k210::cycles();
    let mut y = [0.0f32; NFFT];
    f.irfft(&yr, &yi, &mut y);
    let gain = 1.0 / (NFFT as f32 / hop as f32 * 0.375); // sum of hann^2 over the overlapping frames
    for n in 0..NFFT {
        st.ola[n] += y[n] * st.win[n] * gain;
    }
    let mut sum = 0.0;
    for n in 0..hop {
        sum += st.ola[n];
    }
    st.ola.copy_within(hop.., 0);
    for v in st.ola[NFFT - hop..].iter_mut() {
        *v = 0.0;
    }
    let c5 = k210::cycles();
    t.proj += c1 - c0;
    t.src += c2 - c1;
    t.stft += c3 - c2;
    t.glue += c4 - c3;
    t.istft += c5 - c4;
    sum
}

/// The projection for FB frames per pass over the weights (each weight read once per FB frames), 2 output rows x FB
/// frames of independent accumulators (hides the FPU's fused multiply-add latency). out[f][o].
const FB: usize = 4;
#[inline(always)]
fn fma(a: f32, b: f32, c: f32) -> f32 {
    let r: f32;
    unsafe { core::arch::asm!("fmadd.s {0}, {1}, {2}, {3}", out(freg) r, in(freg) a, in(freg) b, in(freg) c, options(pure, nomem, nostack)) };
    r
}
#[inline(never)]
fn proj_batched(x: &[[f32; CH]; FB], out: &mut [[f32; OUT]; FB]) {
    let w = unsafe { &*core::ptr::addr_of!(W) };
    let bias = unsafe { &*core::ptr::addr_of!(BIAS) };
    for o in (0..OUT).step_by(2) {
        let (r0, r1) = (&w[o * CH..o * CH + CH], &w[(o + 1) * CH..(o + 1) * CH + CH]);
        let mut a = [[0.0f32; FB]; 2];
        for c in 0..CH {
            let (w0, w1) = (r0[c], r1[c]);
            for f in 0..FB {
                let xv = x[f][c];
                a[0][f] = fma(w0, xv, a[0][f]);
                a[1][f] = fma(w1, xv, a[1][f]);
            }
        }
        for f in 0..FB {
            out[f][o] = a[0][f] + bias[o];
            out[f][o + 1] = a[1][f] + bias[o + 1];
        }
    }
}

/// One output row x FBW frames of accumulators per pass: each weight feeds FBW multiply-adds.
#[inline(never)]
fn proj_wide<const FBW: usize>(x: &[[f32; CH]; FBW], out: &mut [[f32; OUT]; FBW]) {
    let w = unsafe { &*core::ptr::addr_of!(W) };
    for o in 0..OUT {
        let r = &w[o * CH..o * CH + CH];
        let mut a = [0.0f32; FBW];
        for c in 0..CH {
            let wv = r[c];
            for f in 0..FBW {
                a[f] = fma(wv, x[f][c], a[f]);
            }
        }
        for f in 0..FBW {
            out[f][o] = a[f];
        }
    }
}

static mut XB: [[f32; CH]; 16] = [[0.0; CH]; 16];
static mut OB: [[f32; OUT]; 16] = [[0.0; OUT]; 16];

/// proj_wide::<8> on rows o0..o1 of the static 8-frame buffers (XB / OB), for the two-hart split.
#[inline(never)]
fn wide8_rows(o0: usize, o1: usize) {
    let w = unsafe { &*core::ptr::addr_of!(W) };
    let x = unsafe { &*(core::ptr::addr_of!(XB) as *const [[f32; CH]; 8]) };
    let out = unsafe { &mut *(core::ptr::addr_of_mut!(OB) as *mut [[f32; OUT]; 8]) };
    for o in o0..o1 {
        let r = &w[o * CH..o * CH + CH];
        let mut a = [0.0f32; 8];
        for c in 0..CH {
            let wv = r[c];
            for f in 0..8 {
                a[f] = fma(wv, x[f][c], a[f]);
            }
        }
        for f in 0..8 {
            out[f][o] = a[f];
        }
    }
}

static MODE: AtomicU32 = AtomicU32::new(0); // hart 1's job: 0 = proj_2x8 upper half, 1 = wide8_rows upper half

fn bench_wide8_dual(hz: u32) {
    let macs = (OUT * CH) as f64;
    let c0 = k210::cycles();
    for _ in 0..4 { wide8_rows(0, OUT); }
    let one = (k210::cycles() - c0) as f64 / 4.0 / 8.0;
    let ref700 = unsafe { (*core::ptr::addr_of!(OB))[3][700] };
    MODE.store(1, Ordering::Release);
    let c0 = k210::cycles();
    for _ in 0..4 {
        let g = GO.load(Ordering::Relaxed) + 1;
        GO.store(g, Ordering::Release);
        wide8_rows(0, OUT / 2);
        while DONE.load(Ordering::Acquire) != g {}
    }
    let two = (k210::cycles() - c0) as f64 / 4.0 / 8.0;
    MODE.store(0, Ordering::Release);
    let d = (ref700 - unsafe { (*core::ptr::addr_of!(OB))[3][700] }).abs();
    for (name, pf) in [("wide x8, hart 0 alone", one), ("wide x8, both harts  ", two)] {
        println!("proj {name} @ {} MHz: {:.2} cyc/MAC (wall) -> hop 256 {:.1}%, hop 128 {:.1}% of a second", hz / 1_000_000,
                 pf / macs, pf * 93.75 / hz as f64 * 100.0, pf * 187.5 / hz as f64 * 100.0);
    }
    println!("  row 700 split vs single diff {:.1e}", d);
}

fn bench_wide<const FBW: usize>(rng: &mut Rng, hz: u32) {
    // static buffers: 16 frames of in + out is 90 KB, past the 64 KB stack
    let xb: &mut [[f32; CH]; FBW] = unsafe { &mut *(core::ptr::addr_of_mut!(XB) as *mut [[f32; CH]; FBW]) };
    for f in 0..FBW { for c in 0..CH { xb[f][c] = rng.unit(); } }
    let ob: &mut [[f32; OUT]; FBW] = unsafe { &mut *(core::ptr::addr_of_mut!(OB) as *mut [[f32; OUT]; FBW]) };
    let c0 = k210::cycles();
    for _ in 0..4 { proj_wide::<FBW>(xb, ob); }
    let per_frame = (k210::cycles() - c0) / 4 / FBW as u64;
    println!("proj wide x{FBW} @ {} MHz: {:.2} cyc/MAC -> hop 256 {:.1}%, hop 128 {:.1}% of a hart", hz / 1_000_000,
             per_frame as f64 / (OUT * CH) as f64, per_frame as f64 * 93.75 / hz as f64 * 100.0, per_frame as f64 * 187.5 / hz as f64 * 100.0);
}

/// 8 frames interleaved (xt[c][f]: one cache line holds input c of all 8 frames), 2 weight rows x 8 frames of
/// accumulators: each loaded input feeds two rows, 26 instructions per 16 MACs. Output rows o0..o1 (even count).
#[inline(never)]
fn proj_2x8(xt: &[[f32; 8]; CH], out: &mut [[f32; 8]; OUT], o0: usize, o1: usize) {
    let w = unsafe { &*core::ptr::addr_of!(W) };
    let mut o = o0;
    while o < o1 {
        let (r0, r1) = (&w[o * CH..o * CH + CH], &w[(o + 1) * CH..(o + 1) * CH + CH]);
        let (mut a, mut b) = ([0.0f32; 8], [0.0f32; 8]);
        for c in 0..CH {
            let (w0, w1, xv) = (r0[c], r1[c], &xt[c]);
            for f in 0..8 {
                a[f] = fma(w0, xv[f], a[f]);
                b[f] = fma(w1, xv[f], b[f]);
            }
        }
        out[o] = a;
        out[o + 1] = b;
        o += 2;
    }
}

/// proj_2x8 with the 16 accumulators as named scalars (the array version's speed swung 2.5x with opt-level as the
/// compiler kept or spilled them). Rows o0..o1 (even count).
#[inline(never)]
fn proj_2x8s(xt: &[[f32; 8]; CH], out: &mut [[f32; 8]; OUT], o0: usize, o1: usize) {
    let w = unsafe { &*core::ptr::addr_of!(W) };
    let mut o = o0;
    while o < o1 {
        let (r0, r1) = (&w[o * CH..o * CH + CH], &w[(o + 1) * CH..(o + 1) * CH + CH]);
        let (mut a0, mut a1, mut a2, mut a3, mut a4, mut a5, mut a6, mut a7) = (0f32, 0f32, 0f32, 0f32, 0f32, 0f32, 0f32, 0f32);
        let (mut b0, mut b1, mut b2, mut b3, mut b4, mut b5, mut b6, mut b7) = (0f32, 0f32, 0f32, 0f32, 0f32, 0f32, 0f32, 0f32);
        for c in 0..CH {
            let (w0, w1) = (r0[c], r1[c]);
            let x = &xt[c];
            a0 = fma(w0, x[0], a0); b0 = fma(w1, x[0], b0);
            a1 = fma(w0, x[1], a1); b1 = fma(w1, x[1], b1);
            a2 = fma(w0, x[2], a2); b2 = fma(w1, x[2], b2);
            a3 = fma(w0, x[3], a3); b3 = fma(w1, x[3], b3);
            a4 = fma(w0, x[4], a4); b4 = fma(w1, x[4], b4);
            a5 = fma(w0, x[5], a5); b5 = fma(w1, x[5], b5);
            a6 = fma(w0, x[6], a6); b6 = fma(w1, x[6], b6);
            a7 = fma(w0, x[7], a7); b7 = fma(w1, x[7], b7);
        }
        out[o] = [a0, a1, a2, a3, a4, a5, a6, a7];
        out[o + 1] = [b0, b1, b2, b3, b4, b5, b6, b7];
        o += 2;
    }
}

static mut XT: [[f32; 8]; CH] = [[0.0; 8]; CH];
static mut OT: [[f32; 8]; OUT] = [[0.0; 8]; OUT];

// hart 1 runs the upper half of the rows each time GO advances
use core::sync::atomic::{AtomicU32, Ordering};
static GO: AtomicU32 = AtomicU32::new(0);
static DONE: AtomicU32 = AtomicU32::new(0);
const SPLIT: usize = OUT / 2 / 2 * 2;

fn hart1() -> ! {
    let mut seen = 0;
    loop {
        let g = GO.load(Ordering::Acquire);
        if g != seen {
            seen = g;
            let xt = unsafe { &*core::ptr::addr_of!(XT) };
            let ot = unsafe { &mut *core::ptr::addr_of_mut!(OT) };
            match MODE.load(Ordering::Acquire) { 1 => wide8_rows(OUT / 2, OUT), 2 => proj_2x8s(xt, ot, SPLIT, OUT), _ => proj_2x8(xt, ot, SPLIT, OUT) }
            DONE.store(g, Ordering::Release);
        }
    }
}

fn bench_2x8s(hz: u32) {
    let xt = unsafe { &*core::ptr::addr_of!(XT) };
    let ot = unsafe { &mut *core::ptr::addr_of_mut!(OT) };
    let macs = (OUT * CH) as f64;
    let c0 = k210::cycles();
    for _ in 0..4 { proj_2x8s(xt, ot, 0, OUT); }
    let one = (k210::cycles() - c0) as f64 / 4.0 / 8.0;
    let r = ot[700];
    MODE.store(2, Ordering::Release);
    let c0 = k210::cycles();
    for _ in 0..4 {
        let g = GO.load(Ordering::Relaxed) + 1;
        GO.store(g, Ordering::Release);
        proj_2x8s(xt, ot, 0, SPLIT);
        while DONE.load(Ordering::Acquire) != g {}
    }
    let two = (k210::cycles() - c0) as f64 / 4.0 / 8.0;
    MODE.store(0, Ordering::Release);
    let w = unsafe { &*core::ptr::addr_of!(W) };
    let mut plain = 0.0f32; for c in 0..CH { plain += w[700 * CH + c] * xt[c][5]; }
    for (name, pf) in [("2x8 scalars, hart 0 alone", one), ("2x8 scalars, both harts  ", two)] {
        println!("proj {name} @ {} MHz: {:.2} cyc/MAC (wall) -> hop 256 {:.1}%, hop 128 {:.1}% of a second", hz / 1_000_000,
                 pf / macs, pf * 93.75 / hz as f64 * 100.0, pf * 187.5 / hz as f64 * 100.0);
    }
    println!("  row 700: split vs single {:.1e}, vs plain loop {:.1e}", (r[5] - ot[700][5]).abs(), (plain - ot[700][5]).abs());
}

fn bench_2x8(rng: &mut Rng, hz: u32) {
    let xt = unsafe { &mut *core::ptr::addr_of_mut!(XT) };
    for c in 0..CH { for f in 0..8 { xt[c][f] = rng.unit(); } }
    let ot = unsafe { &mut *core::ptr::addr_of_mut!(OT) };
    let macs = (OUT * CH) as f64;
    let show = |name: &str, cyc_per_pass: u64| {
        let per_frame = cyc_per_pass as f64 / 8.0;
        println!("{name} @ {} MHz: {:.2} cyc/MAC (wall) -> hop 256 {:.1}%, hop 128 {:.1}% of a second", hz / 1_000_000,
                 per_frame / macs, per_frame * 93.75 / hz as f64 * 100.0, per_frame * 187.5 / hz as f64 * 100.0);
    };
    let c0 = k210::cycles();
    for _ in 0..4 { proj_2x8(xt, ot, 0, OUT); }
    show("proj 2x8, hart 0 alone ", (k210::cycles() - c0) / 4);
    let check = ot[700];
    let c0 = k210::cycles();
    for _ in 0..4 {
        let g = GO.load(Ordering::Relaxed) + 1;
        GO.store(g, Ordering::Release);
        proj_2x8(xt, ot, 0, SPLIT);
        while DONE.load(Ordering::Acquire) != g {}
    }
    show("proj 2x8, both harts   ", (k210::cycles() - c0) / 4);
    let d = check.iter().zip(ot[700].iter()).map(|(a, b)| (a - b).abs()).fold(0.0f32, f32::max);
    let w = unsafe { &*core::ptr::addr_of!(W) };
    let mut plain = 0.0f32; for c in 0..CH { plain += w[700 * CH + c] * xt[c][3]; }
    println!("  row 700: hart-split vs single diff {:.1e}, vs plain loop {:.1e}", d, (plain - ot[700][3]).abs());
}

/// One second of audio at `hop`: (stage cycles, total cycles, checksum).
fn second(f: &Fft, hop: usize) -> (Times, u64, f32) {
    let mut st = State {
        win: [0.0; NFFT],
        srcbuf: [0.0; NFFT],
        ola: [0.0; NFFT],
        phase: 0.0,
        cos_t: [0.0; 1024],
        sin_t: [0.0; 1024],
        rng: Rng(0x1234_5678),
    };
    for n in 0..NFFT {
        st.win[n] = 0.5 - 0.5 * cosf(2.0 * PI * n as f32 / NFFT as f32);
    }
    for j in 0..1024 {
        st.cos_t[j] = cosf(2.0 * PI * j as f32 / 1024.0);
        st.sin_t[j] = sinf(2.0 * PI * j as f32 / 1024.0);
    }
    let mut rng = Rng(42);
    let mut x = [0.0f32; CH];
    let (mut prev, mut cur) = ([0.0f32; CH], [0.0f32; CH]);
    let mut t = Times::default();
    let frames = SR as usize / hop;
    let mut sum = 0.0;
    let c0 = k210::cycles();
    for i in 0..frames {
        // hop 128: every other head frame sits between two decoder frames: linear interpolation + depthwise 3-tap
        if hop == 256 || i % 2 == 0 {
            prev = cur;
            for v in cur.iter_mut() {
                *v = rng.unit();
            }
            x = cur;
        } else {
            for c in 0..CH {
                x[c] = 0.5 * (prev[c] + cur[c]) * 0.9 + 0.05 * (prev[c] + cur[c]);
            }
        }
        let f0 = 180.0 + 40.0 * sinf(i as f32 * 0.05);
        sum += frame(f, &mut st, &x, hop, f0, &mut t);
    }
    (t, k210::cycles() - c0, sum)
}

fn report(hop: usize, hz: u32, t: Times, total: u64) {
    let frames = SR as u64 / hop as u64;
    let pct = |c: u64| c as f64 / hz as f64 * 100.0; // % of one hart for 1 s of audio
    println!(
        "hop {:3} @ {} MHz: {:5.1}% of a hart per second of audio ({} frames, {} kcyc/frame) | proj {:4.1}% src {:4.1}% stft {:4.1}% glue {:4.1}% istft+ola {:4.1}%",
        hop, hz / 1_000_000, pct(total), frames, total / frames / 1000,
        pct(t.proj), pct(t.src), pct(t.stft), pct(t.glue), pct(t.istft)
    );
}

/// FPU throughput with no memory traffic: N independent fmadd.s chains, 4096 rounds. Returns cycles per fmadd.
#[inline(never)]
fn fpu_rate<const N: usize>() -> f64 {
    let mut a = [1.0f32; N];
    let (x, y) = (core::hint::black_box(0.999_999f32), core::hint::black_box(1e-7f32));
    let c0 = k210::cycles();
    for _ in 0..4096 {
        for v in a.iter_mut() {
            *v = fma(*v, x, y);
        }
    }
    let dc = k210::cycles() - c0;
    core::hint::black_box(&a);
    dc as f64 / (4096 * N) as f64
}

/// True register-only throughput: an asm loop of 8 independent `op` instructions on ft0..ft7 (+ 2 integer loop
/// instructions), 4096 iterations. Cycles per FP instruction.
macro_rules! asm_rate {
    ($op:literal) => {{
        let n: usize = 4096;
        let c0 = k210::cycles();
        unsafe {
            core::arch::asm!(
                "fmv.w.x ft8, zero", "fmv.w.x ft9, zero",
                "fmv.w.x ft0, zero", "fmv.w.x ft1, zero", "fmv.w.x ft2, zero", "fmv.w.x ft3, zero",
                "fmv.w.x ft4, zero", "fmv.w.x ft5, zero", "fmv.w.x ft6, zero", "fmv.w.x ft7, zero",
                "2:",
                concat!($op, " ft0, ft0, ft8, ft9"), concat!($op, " ft1, ft1, ft8, ft9"),
                concat!($op, " ft2, ft2, ft8, ft9"), concat!($op, " ft3, ft3, ft8, ft9"),
                concat!($op, " ft4, ft4, ft8, ft9"), concat!($op, " ft5, ft5, ft8, ft9"),
                concat!($op, " ft6, ft6, ft8, ft9"), concat!($op, " ft7, ft7, ft8, ft9"),
                "addi {n}, {n}, -1", "bnez {n}, 2b",
                n = inout(reg) n => _,
                out("ft0") _, out("ft1") _, out("ft2") _, out("ft3") _, out("ft4") _, out("ft5") _, out("ft6") _, out("ft7") _,
                out("ft8") _, out("ft9") _, options(nostack, nomem),
            );
        }
        (k210::cycles() - c0) as f64 / (4096.0 * 8.0)
    }};
}

macro_rules! asm_rate2 {
    ($op:literal) => {{
        let n: usize = 4096;
        let c0 = k210::cycles();
        unsafe {
            core::arch::asm!(
                "fmv.w.x ft8, zero",
                "fmv.w.x ft0, zero", "fmv.w.x ft1, zero", "fmv.w.x ft2, zero", "fmv.w.x ft3, zero",
                "fmv.w.x ft4, zero", "fmv.w.x ft5, zero", "fmv.w.x ft6, zero", "fmv.w.x ft7, zero",
                "2:",
                concat!($op, " ft0, ft0, ft8"), concat!($op, " ft1, ft1, ft8"), concat!($op, " ft2, ft2, ft8"), concat!($op, " ft3, ft3, ft8"),
                concat!($op, " ft4, ft4, ft8"), concat!($op, " ft5, ft5, ft8"), concat!($op, " ft6, ft6, ft8"), concat!($op, " ft7, ft7, ft8"),
                "addi {n}, {n}, -1", "bnez {n}, 2b",
                n = inout(reg) n => _,
                out("ft0") _, out("ft1") _, out("ft2") _, out("ft3") _, out("ft4") _, out("ft5") _, out("ft6") _, out("ft7") _,
                out("ft8") _, options(nostack, nomem),
            );
        }
        (k210::cycles() - c0) as f64 / (4096.0 * 8.0)
    }};
}

/// Load throughput, asm: 8 independent flw per iteration. `stride` bytes between iterations (0 = the same 32 bytes,
/// L1-resident; 32 = streaming through `buf`). Cycles per flw.
fn asm_load_rate(buf: &[f32], stride: usize, iters: usize) -> f64 {
    let p = buf.as_ptr();
    let c0 = k210::cycles();
    unsafe {
        core::arch::asm!(
            "2:",
            "flw ft0, 0({p})", "flw ft1, 4({p})", "flw ft2, 8({p})", "flw ft3, 12({p})",
            "flw ft4, 16({p})", "flw ft5, 20({p})", "flw ft6, 24({p})", "flw ft7, 28({p})",
            "add {p}, {p}, {s}",
            "addi {n}, {n}, -1", "bnez {n}, 2b",
            p = inout(reg) p => _, s = in(reg) stride, n = inout(reg) iters => _,
            out("ft0") _, out("ft1") _, out("ft2") _, out("ft3") _, out("ft4") _, out("ft5") _, out("ft6") _, out("ft7") _,
            options(nostack, readonly),
        );
    }
    (k210::cycles() - c0) as f64 / (iters * 8) as f64
}

/// Register-only integer multiply-add: 8 independent `mul` + `add` pairs.
fn asm_imac() -> f64 {
    let n: usize = 4096;
    let c0 = k210::cycles();
    unsafe {
        core::arch::asm!(
            "li t0, 3", "li t1, 0", "li t2, 0", "li t3, 0", "li t4, 0", "li t5, 0", "li t6, 0", "li a6, 0", "li a7, 0",
            "2:",
            "mul s2, t0, t1", "add t1, t1, s2", "mul s3, t0, t2", "add t2, t2, s3",
            "mul s4, t0, t3", "add t3, t3, s4", "mul s5, t0, t4", "add t4, t4, s5",
            "mul s6, t0, t5", "add t5, t5, s6", "mul s7, t0, t6", "add t6, t6, s7",
            "mul s8, t0, a6", "add a6, a6, s8", "mul s9, t0, a7", "add a7, a7, s9",
            "addi {n}, {n}, -1", "bnez {n}, 2b",
            n = inout(reg) n => _,
            out("t0") _, out("t1") _, out("t2") _, out("t3") _, out("t4") _, out("t5") _, out("t6") _, out("a6") _, out("a7") _,
            out("s2") _, out("s3") _, out("s4") _, out("s5") _, out("s6") _, out("s7") _, out("s8") _, out("s9") _,
            options(nostack, nomem),
        );
    }
    (k210::cycles() - c0) as f64 / (4096.0 * 8.0)
}

/// fmul.s / fadd.s throughput: 8 independent chains each, cycles per instruction.
#[inline(never)]
fn fmul_fadd_rate() -> (f64, f64) {
    let mut a = [1.0f32; 8];
    let x = core::hint::black_box(0.999_999f32);
    let c0 = k210::cycles();
    for _ in 0..4096 {
        for v in a.iter_mut() {
            let r: f32;
            unsafe { core::arch::asm!("fmul.s {0}, {1}, {2}", out(freg) r, in(freg) *v, in(freg) x, options(pure, nomem, nostack)) };
            *v = r;
        }
    }
    let m = (k210::cycles() - c0) as f64 / (4096.0 * 8.0);
    core::hint::black_box(&a);
    let c0 = k210::cycles();
    for _ in 0..4096 {
        for v in a.iter_mut() {
            let r: f32;
            unsafe { core::arch::asm!("fadd.s {0}, {1}, {2}", out(freg) r, in(freg) *v, in(freg) x, options(pure, nomem, nostack)) };
            *v = r;
        }
    }
    let ad = (k210::cycles() - c0) as f64 / (4096.0 * 8.0);
    core::hint::black_box(&a);
    (m, ad)
}

/// Integer multiply-add throughput (i32 mul + add, as an int16 fixed-point MAC would be): 8 chains.
#[inline(never)]
fn imac_rate() -> f64 {
    let mut a = [1i32; 8];
    let x = core::hint::black_box(3i32);
    let y = core::hint::black_box(7i32);
    let c0 = k210::cycles();
    for _ in 0..4096 {
        for v in a.iter_mut() {
            *v = v.wrapping_add(x.wrapping_mul(y ^ *v));
        }
    }
    let r = (k210::cycles() - c0) as f64 / (4096.0 * 8.0);
    core::hint::black_box(&a);
    r
}

/// Load throughput: sum a 1.58 MB array (W) with 8 accumulators, cycles per 4-byte load.
#[inline(never)]
fn load_rate() -> f64 {
    let w = unsafe { &*core::ptr::addr_of!(W) };
    let mut s = [0.0f32; 8];
    let c0 = k210::cycles();
    for ch in w.chunks_exact(8) {
        for k in 0..8 {
            s[k] += ch[k];
        }
    }
    let dc = k210::cycles() - c0;
    core::hint::black_box(&s);
    dc as f64 / w.len() as f64
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    println!("\nheadbench: spectral head + HN glue + iSTFT, f32 on hart 0");
    println!("fpu: fmadd.s cycles each with 1 / 4 / 8 / 16 independent chains: {:.2} / {:.2} / {:.2} / {:.2}",
             fpu_rate::<1>(), fpu_rate::<4>(), fpu_rate::<8>(), fpu_rate::<16>());
    println!("mem: streaming 1.58 MB of f32 (W), cycles per load {:.2}", load_rate());
    println!("asm (registers only, 8 independent): fmadd.s {:.2}, fmul.s {:.2}, fadd.s {:.2} cycles each; int mul+add {:.2} cycles per pair",
             asm_rate!("fmadd.s"), asm_rate2!("fmul.s"), asm_rate2!("fadd.s"), asm_imac());
    {
        let w = unsafe { &*core::ptr::addr_of!(W) };
        let n_stream = w.len() / 8;
        println!("asm loads: L1-resident {:.2}, streaming 1.58 MB {:.2} cycles per flw",
                 asm_load_rate(w, 0, 4096), asm_load_rate(w, 32, n_stream));
    }
    let (m, ad) = fmul_fadd_rate();
    println!("fpu: fmul.s {:.2}, fadd.s {:.2} cycles each (8 chains); int mul+add {:.2} cycles per MAC (8 chains)", m, ad, imac_rate());
    let mut rng = Rng(7);
    let w = unsafe { &mut *core::ptr::addr_of_mut!(W) };
    for v in w.iter_mut() {
        *v = rng.unit() * 0.02;
    }
    let f = Fft::new();
    // FFT check: rfft -> irfft round trip, and one bin against a direct DFT
    let mut x = [0.0f32; NFFT];
    for n in 0..NFFT {
        x[n] = rng.unit();
    }
    let (mut xr, mut xi) = ([0.0f32; BINS], [0.0f32; BINS]);
    f.rfft(&x, &mut xr, &mut xi);
    let mut back = [0.0f32; NFFT];
    f.irfft(&xr, &xi, &mut back);
    let err = x.iter().zip(back.iter()).map(|(a, b)| (a - b).abs()).fold(0.0f32, f32::max);
    let (mut dr, mut di) = (0.0f32, 0.0f32);
    for n in 0..NFFT {
        let a = -2.0 * PI * 37.0 * n as f32 / NFFT as f32;
        dr += x[n] * cosf(a);
        di += x[n] * sinf(a);
    }
    println!("fft check: round trip max err {:.2e}, bin 37 vs DFT err {:.2e}", err, ((xr[37] - dr).abs()).max((xi[37] - di).abs()));
    println!("libm: cosf(1)={:.6} (0.540302) sinf(232)={:.6} (-0.616315)", cosf(1.0), sinf(232.0));
    for &k in &[0usize, 1, 37, 256] {
        let (mut er, mut ei) = (0.0f64, 0.0f64);
        for n in 0..NFFT {
            let a = -2.0 * core::f64::consts::PI * (k * n % NFFT) as f64 / NFFT as f64;
            er += x[n] as f64 * libm::cos(a);
            ei += x[n] as f64 * libm::sin(a);
        }
        println!("  bin {k:3}: fft ({:9.4}, {:9.4})  dft ({:9.4}, {:9.4})", xr[k], xi[k], er, ei);
    }
    for &mhz in &[390u32] {
        let hz = sysctl::set_cpu_hz(mhz * 1_000_000);
        for &hop in &[256usize, 128] {
            let (t, total, sum) = second(&f, hop);
            report(hop, hz, t, total);
            if sum.is_nan() {
                println!("  (NaN checksum)");
            }
        }
    }
    // batched projection: cycles per multiply-add, and the cost of one second of audio at each hop
    let mut xb = [[0.0f32; CH]; FB];
    for f in 0..FB { for c in 0..CH { xb[f][c] = rng.unit(); } }
    let mut ob = [[0.0f32; OUT]; FB];
    for &mhz in &[390u32] {
        let hz = sysctl::set_cpu_hz(mhz * 1_000_000);
        let c0 = k210::cycles();
        for _ in 0..8 { proj_batched(&xb, &mut ob); }
        let dc = (k210::cycles() - c0) / 8;
        let per_frame = dc / FB as u64;
        let macs = (OUT * CH) as u64;
        println!("proj batched x{FB} @ {mhz} MHz: {:.2} cyc/MAC, {} kcyc/frame -> hop 256 {:.1}%, hop 128 {:.1}% of a hart",
                 per_frame as f64 / macs as f64, per_frame / 1000, per_frame as f64 * 93.75 / hz as f64 * 100.0, per_frame as f64 * 187.5 / hz as f64 * 100.0);
    }
    // same result as the per-frame loop?
    let mut one = [0.0f32; OUT];
    { let w = unsafe { &*core::ptr::addr_of!(W) }; for o in 0..OUT { let mut acc = 0.0; for c in 0..CH { acc += w[o * CH + c] * xb[2][c]; } one[o] = acc; } }
    let d = one.iter().zip(ob[2].iter()).map(|(a, b)| (a - b).abs()).fold(0.0f32, f32::max);
    println!("batched vs plain max diff {:.2e}", d);
    let hz = sysctl::set_cpu_hz(390_000_000);
    bench_wide::<8>(&mut rng, hz);
    k210_rt::start_hart1(hart1);
    for &mhz in &[390u32] {
        let hz = sysctl::set_cpu_hz(mhz * 1_000_000);
        bench_2x8(&mut rng, hz);
        bench_2x8s(hz);
        bench_wide::<8>(&mut rng, hz);     // fills XB with fresh inputs
        bench_wide8_dual(hz);
    }
    sysctl::set_cpu_hz(390_000_000);
    println!("stack used {} bytes, guard intact {}", k210_rt::stack_used(0), k210_rt::stack_guard_intact(0));
    println!("headbench done");
    k210::idle()
}

#[panic_handler]
fn panic(info: &core::panic::PanicInfo) -> ! {
    println!("PANIC {info}");
    k210::idle()
}

#[no_mangle]
fn trap_handler(mcause: usize, mepc: usize, mtval: usize) -> ! {
    println!("TRAP hart {} mcause {mcause:#x} mepc {mepc:#x} mtval {mtval:#x}", k210_rt::hart_id());
    k210::idle()
}
