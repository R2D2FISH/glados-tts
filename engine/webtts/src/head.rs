//! The last stage off the board, batched: the harmonic source, the spectral head and the iSTFT (ttsrun's render_line).
//!
//! Head frames don't depend on each other, so L of them go through every step side by side, one per vector lane: the
//! projections, both FFTs, the per-bin maths. One generic body is compiled for each instruction set (`render_*`,
//! picked in kern.rs), with L = 16 for AVX-512 and 8 elsewhere. It does the scalar code's
//! operations in the scalar code's order, without fused multiply-adds, so every version gives identical samples.

use crate::{BINS, CH, HALF, HOP, NFFT, OUT, SR};

/// Samples per head frame.
const H2: usize = HOP / 2;
/// Rows per block of the projections.
const ROWS: usize = 8;
const NOISE_SEED: u32 = 0x9E37_79B9;
/// Head frames overlapping at a sample.
const OVER: usize = NFFT / H2;

/// Renders a line and hands its samples out in order, as they become final.
pub type Render = unsafe fn(&Head, &Line, &mut dyn FnMut(&[i16]));

pub struct Line<'a> {
    pub dec: &'a [f32], // the decoder's output [t][CH]
    pub f0: &'a [f64],  // per head frame, 2 (t - 1) + 1 of them: Hz
    pub vf: &'a [f64],  // and the source's level
}

/// An int8 projection's weights as f32, in blocks of ROWS rows: [block][column][ROWS], the last block zero padded.
struct Proj {
    w: Vec<f32>,
    cols: usize,
}

impl Proj {
    fn new(q: &[i8], cols: usize) -> Proj {
        let n = ROWS;
        let rows = q.len() / cols;
        assert_eq!(q.len(), rows * cols);
        let mut w = vec![0.0; rows.next_multiple_of(n) * cols];
        for (i, &v) in q.iter().enumerate() {
            let (r, c) = (i / cols, i % cols);
            w[(r / n * cols + c) * n + r % n] = v as f32;
        }
        Proj { w, cols }
    }
}

pub struct Head {
    dw: [Vec<f32>; 3], // the depthwise taps, [CH] each
    dwb: Vec<f32>,
    down: Option<(Proj, Vec<f32>)>, // low-rank head: CH -> rank, row scales
    proj: Proj,                     // -> OUT
    hs: Vec<f32>,
    hb: Vec<f32>,
    fft: Fft,
    win: [f32; NFFT],
    env: [f32; H2], // the summed squared window where OVER frames overlap
}

impl Head {
    /// dw: [CH][3]; hq: [OUT][CH], or [OUT][rank] after the first factor `down` ([rank][CH], its row scales).
    pub fn new(dw: &[f32], dwb: Vec<f32>, down: Option<(&[i8], Vec<f32>)>, hq: &[i8], hs: Vec<f32>, hb: Vec<f32>) -> Head {
        assert!(dw.len() == CH * 3 && dwb.len() == CH && hs.len() == OUT && hb.len() == OUT);
        let win: [f32; NFFT] = core::array::from_fn(|k| (0.5 - 0.5 * libm::cos(2.0 * core::f64::consts::PI * k as f64 / NFFT as f64)) as f32);
        Head {
            dw: core::array::from_fn(|j| dw.iter().skip(j).step_by(3).copied().collect()),
            dwb,
            proj: Proj::new(hq, hq.len() / OUT),
            down: down.map(|(q, s)| (Proj::new(q, CH), s)),
            hs, hb,
            fft: Fft::new(),
            env: core::array::from_fn(|r| (0..OVER).rev().fold(0.0, |e, k| e + win[r + k * H2] * win[r + k * H2])),
            win,
        }
    }
}

// ---- maths (main.rs's, without branches) ----
/// The low bits of a whole number k, |k| < 2^22 (two's complement): its mantissa's, once added to 1.5 * 2^23. A plain
/// `k as i32` saturates, which compilers only vectorize well for AVX-512.
#[inline(always)]
fn low_bits(k: f32) -> u32 {
    (k + 12_582_912.0).to_bits()
}
#[inline(always)]
fn low_bits_f64(k: f64) -> u64 {
    (k + 6_755_399_441_055_744.0).to_bits()
}
#[inline(always)]
fn roundf(x: f32) -> f32 {
    (x + 0.5).floor()
}
#[inline(always)]
fn exp_fast(x: f32) -> f32 {
    let x = x.clamp(-87.0, 88.0);
    let n = roundf(x * core::f32::consts::LOG2_E);
    let f = x - n * 0.693_145_75 - n * 1.428_606_8e-6;
    let p = 1.0 + f * (1.0 + f * (0.5 + f * (1.0 / 6.0 + f * (1.0 / 24.0 + f * (1.0 / 120.0 + f * (1.0 / 720.0))))));
    p * f32::from_bits(low_bits(n + 127.0) << 23)
}
#[inline(always)]
fn noise_phase(i: u32) -> f32 {
    let mut h = i.wrapping_add(NOISE_SEED);
    h ^= h >> 16;
    h = h.wrapping_mul(0x7FEB_352D);
    h ^= h >> 15;
    h = h.wrapping_mul(0x846C_A68B);
    h ^= h >> 16;
    (h >> 8) as i32 as f32 * (core::f32::consts::TAU / 16_777_216.0)
}
#[inline(always)]
fn sincos_fast(x: f32) -> (f32, f32) {
    let k = roundf(x * core::f32::consts::FRAC_2_PI);
    let r = ((x - k * 1.570_312_5) - k * 4.837_513e-4) - k * 7.549_79e-8;
    let r2 = r * r;
    let s = r + r * r2 * (-1.0 / 6.0 + r2 * (1.0 / 120.0 + r2 * (-1.0 / 5040.0 + r2 * (1.0 / 362_880.0))));
    let c = 1.0 + r2 * (-0.5 + r2 * (1.0 / 24.0 + r2 * (-1.0 / 720.0 + r2 * (1.0 / 40320.0))));
    // the quadrant by selection, not a branch: (s, c), (c, -s), (-s, -c), (-c, s)
    let q = low_bits(k);
    let (a, b) = if q & 1 == 0 { (s, c) } else { (c, s) };
    (if q & 2 == 0 { a } else { -a }, if q.wrapping_add(1) & 2 == 0 { b } else { -b })
}

#[inline(always)]
fn sin_f64(x: f64) -> f64 {
    let k = (x * core::f64::consts::FRAC_2_PI + 0.5).floor();
    let r = (x - k * 1.570_796_326_734_125_6) - k * 6.077_100_506_506_192e-11;
    let r2 = r * r;
    let s = r * (1.0 + r2 * (-1.0 / 6.0 + r2 * (1.0 / 120.0 + r2 * (-1.0 / 5040.0 + r2 * (1.0 / 362_880.0
        + r2 * (-1.0 / 39_916_800.0 + r2 * (1.0 / 6_227_020_800.0 + r2 * (-1.0 / 1_307_674_368_000.0))))))));
    let c = 1.0 + r2 * (-0.5 + r2 * (1.0 / 24.0 + r2 * (-1.0 / 720.0 + r2 * (1.0 / 40320.0 + r2 * (-1.0 / 3_628_800.0
        + r2 * (1.0 / 479_001_600.0 + r2 * (-1.0 / 87_178_291_200.0 + r2 * (1.0 / 20_922_789_888_000.0))))))));
    let q = low_bits_f64(k);
    let v = if q & 1 == 0 { s } else { c };
    if q & 2 == 0 { v } else { -v }
}

// ---- L real FFT pairs at once (main.rs's, radix 2) ----
struct Fft {
    tw: [(f32, f32); HALF / 2],
    rev: [u16; HALF],
    rt: [(f32, f32); HALF + 1],
}

impl Fft {
    fn new() -> Self {
        let cis = |k: usize, n: usize| {
            let a = -2.0 * core::f64::consts::PI * k as f64 / n as f64;
            (libm::cos(a) as f32, libm::sin(a) as f32)
        };
        Fft {
            tw: core::array::from_fn(|k| cis(k, HALF)),
            rev: core::array::from_fn(|i| ((i as u32).reverse_bits() >> (32 - HALF.trailing_zeros())) as u16),
            rt: core::array::from_fn(|k| cis(k, NFFT)),
        }
    }

    #[inline(always)]
    fn cfft<const L: usize>(&self, re: &mut [[f32; L]; HALF], im: &mut [[f32; L]; HALF], inv: bool) {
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
                    let (ra, ia, rb, ib) = (re[a], im[a], re[b], im[b]);
                    for f in 0..L {
                        let tr = rb[f] * wr - ib[f] * wi;
                        let ti = rb[f] * wi + ib[f] * wr;
                        re[b][f] = ra[f] - tr;
                        im[b][f] = ia[f] - ti;
                        re[a][f] = ra[f] + tr;
                        im[a][f] = ia[f] + ti;
                    }
                }
            }
            len <<= 1;
        }
    }

    /// z: the even samples and the odd ones (overwritten).
    #[inline(always)]
    fn rfft<const L: usize>(&self, zr: &mut [[f32; L]; HALF], zi: &mut [[f32; L]; HALF], xr: &mut [[f32; L]; BINS], xi: &mut [[f32; L]; BINS]) {
        self.cfft(zr, zi, false);
        for k in 0..=HALF {
            let (ar, ai, br, bi) = (zr[k % HALF], zi[k % HALF], zr[(HALF - k) % HALF], zi[(HALF - k) % HALF]);
            let (wr, wi) = self.rt[k];
            for f in 0..L {
                let (er, ei) = (0.5 * (ar[f] + br[f]), 0.5 * (ai[f] - bi[f]));
                let (dr, di) = (0.5 * (ar[f] - br[f]), 0.5 * (ai[f] + bi[f]));
                xr[k][f] = er + di * wr - -dr * wi;
                xi[k][f] = ei + di * wi + -dr * wr;
            }
        }
    }

    /// The inverse, not yet scaled by 1 / HALF.
    #[inline(always)]
    fn irfft<const L: usize>(&self, xr: &[[f32; L]; BINS], xi: &[[f32; L]; BINS], zr: &mut [[f32; L]; HALF], zi: &mut [[f32; L]; HALF]) {
        for k in 0..HALF {
            let (ar, ai, br, bi) = (xr[k], xi[k], xr[HALF - k], xi[HALF - k]);
            let (wr, wi) = (self.rt[k].0, -self.rt[k].1);
            for f in 0..L {
                let (er, ei) = (0.5 * (ar[f] + br[f]), 0.5 * (ai[f] - bi[f]));
                let (dr, di) = (0.5 * (ar[f] - br[f]), 0.5 * (ai[f] + bi[f]));
                let (or_, oi) = (dr * wr - di * wi, dr * wi + di * wr);
                zr[k][f] = er - oi;
                zi[k][f] = ei + or_;
            }
        }
        self.cfft(zr, zi, true);
    }
}

/// The harmonic source for the whole line: equal harmonics up to 0.95 Nyquist, in closed form.
#[inline(always)]
fn source(f0: &[f64], vf: &[f64]) -> Vec<f32> {
    let two_pi = 2.0 * core::f64::consts::PI;
    let (inv_h2, k_num, w_per_hz) = (1.0 / H2 as f64, 0.95 * SR as f64 / 2.0, two_pi / SR as f64);
    let mut src = vec![0.0f32; (f0.len() - 1) * H2];
    let mut cum = 0.0f64;
    for (i0, out) in src.chunks_exact_mut(H2).enumerate() {
        let at: [f64; H2] = core::array::from_fn(|r| (i0 * H2 + r) as f64 * inv_h2 - i0 as f64);
        let f: [f64; H2] = core::array::from_fn(|r| (1.0 - at[r]) * f0[i0] + at[r] * f0[i0 + 1]);
        // the phase is a running sum: the one serial step
        let mut phase = [0.0f64; H2];
        for r in 0..H2 {
            cum += w_per_hz * f[r];
            phase[r] = cum;
        }
        for r in 0..H2 {
            let v = (1.0 - at[r]) * vf[i0] + at[r] * vf[i0 + 1];
            let phi = phase[r] - two_pi * (phase[r] / two_pi).floor();
            let k = (k_num / f[r]).floor().max(1.0);
            let den = sin_f64(phi * 0.5);
            let ok = den.abs() > 1e-6;
            let e = sin_f64(k * phi * 0.5) * sin_f64((k + 1.0) * phi * 0.5) / if ok { den } else { 1.0 };
            out[r] = (if ok { e } else { 0.0 } * v) as f32;
        }
    }
    src
}

/// out[row][f] = sum over c of w[row][c] * x[c][f], the terms added in column order; N rows' sums stay in registers.
#[inline(always)]
fn project<const L: usize>(p: &Proj, x: &[[f32; L]], out: &mut [[f32; L]]) {
    let x = &x[..p.cols];
    for (w, out) in p.w.chunks_exact(p.cols * ROWS).zip(out.chunks_exact_mut(ROWS)) {
        let mut acc = [[0.0f32; L]; ROWS];
        for (w, x) in w.chunks_exact(ROWS).zip(x) {
            for r in 0..ROWS {
                for f in 0..L {
                    acc[r][f] += w[r] * x[f];
                }
            }
        }
        out.copy_from_slice(&acc);
    }
}

/// project, 16 lanes: by hand, as the compiler vectorizes this size along the wrong axis (12x slower).
#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx512f")]
fn project_avx512(p: &Proj, x: &[[f32; 16]], out: &mut [[f32; 16]]) {
    use std::arch::x86_64::*;
    let x = &x[..p.cols];
    for (w, out) in p.w.chunks_exact(p.cols * ROWS).zip(out.chunks_exact_mut(ROWS)) {
        let mut acc = [_mm512_setzero_ps(); ROWS];
        for (w, x) in w.chunks_exact(ROWS).zip(x) {
            let x = unsafe { _mm512_loadu_ps(x.as_ptr()) };
            for r in 0..ROWS {
                acc[r] = _mm512_add_ps(acc[r], _mm512_mul_ps(_mm512_set1_ps(w[r]), x));
            }
        }
        for (o, a) in out.iter_mut().zip(acc) {
            unsafe { _mm512_storeu_ps(o.as_mut_ptr(), a) };
        }
    }
}

#[inline(always)]
fn render<const L: usize>(h: &Head, line: &Line, emit: &mut dyn FnMut(&[i16]), project: impl Fn(&Proj, &[[f32; L]], &mut [[f32; L]])) {
    let (dec, t_dec, t2) = (line.dec, line.dec.len() / CH, line.f0.len());
    let len = (t2 - 1) * H2;
    assert!(t_dec >= 2 && t2 == 2 * (t_dec - 1) + 1 && line.vf.len() == t2);
    let src = source(line.f0, line.vf);
    let src_at = |j: isize| -> f32 {
        let j = if j < 0 { -j } else if j >= len as isize { 2 * (len as isize - 1) - j } else { j } as usize;
        src[j]
    };
    let mut acc = vec![0.0f32; len + NFFT + H2 * L];
    let mut xt = vec![[0.0f32; L]; CH];
    let mut zt = vec![[0.0f32; L]; h.down.as_ref().map_or(0, |d| d.1.len().next_multiple_of(ROWS))];
    let mut hd = vec![[0.0f32; L]; OUT.next_multiple_of(ROWS)];
    let mut u = vec![[0.0f32; CH]; L + 2];
    let (mut zr, mut zi) = ([[0.0f32; L]; HALF], [[0.0f32; L]; HALF]);
    let (mut sr, mut si) = ([[0.0f32; L]; BINS], [[0.0f32; L]; BINS]);
    let (mut yr, mut yi) = ([[0.0f32; L]; BINS], [[0.0f32; L]; BINS]);
    let mut done = HALF; // acc[HALF..done] handed out
    let mut chunk = vec![0i16; 0];
    for t0 in (0..t2).step_by(L) {
        let nf = L.min(t2 - t0);
        // head inputs: the decoder's frames up-sampled by 2, then a depthwise 3-tap (zero padded)
        for (k, u) in u.iter_mut().enumerate() {
            match (t0 + k).checked_sub(1).filter(|&t| t < t2) {
                Some(t) => {
                    let i0 = (t / 2).min(t_dec - 2);
                    let a = if t / 2 > t_dec - 2 { 1.0 } else if t % 2 == 1 { 0.5 } else { 0.0 };
                    let (x0, x1) = (&dec[i0 * CH..(i0 + 1) * CH], &dec[(i0 + 1) * CH..(i0 + 2) * CH]);
                    for c in 0..CH {
                        u[c] = (1.0 - a) * x0[c] + a * x1[c];
                    }
                }
                None => u.fill(0.0),
            }
        }
        for f in 0..L {
            let (u0, u1, u2) = (&u[f], &u[f + 1], &u[f + 2]);
            let mut v = [0.0f32; CH];
            if f < nf {
                let ([w0, w1, w2], b) = (h.dw.each_ref().map(|w| &w[..CH]), &h.dwb[..CH]);
                for c in 0..CH {
                    v[c] = u0[c] * w0[c] + u1[c] * w1[c] + u2[c] * w2[c] + b[c];
                }
            }
            for c in 0..CH {
                xt[c][f] = v[c];
            }
        }
        // the projection, through the low-rank head's first factor (row-scaled, no bias) when there is one
        match &h.down {
            Some((p, s)) => {
                project(p, &xt, &mut zt);
                for (z, &s) in zt.iter_mut().zip(s) {
                    for v in z {
                        *v *= s;
                    }
                }
                project(&h.proj, &zt, &mut hd);
            }
            None => project(&h.proj, &xt, &mut hd),
        }
        for ((y, &s), &b) in hd.iter_mut().zip(&h.hs).zip(&h.hb) {
            for v in y {
                *v = *v * s + b;
            }
        }
        // the source's spectrum
        for f in 0..nf {
            let base = ((t0 + f) * H2) as isize - HALF as isize;
            let mut x = [0.0f32; NFFT];
            if base >= 0 && base as usize + NFFT <= len {
                x.copy_from_slice(&src[base as usize..base as usize + NFFT]);
            } else {
                for (k, v) in x.iter_mut().enumerate() {
                    *v = src_at(base + k as isize);
                }
            }
            for n in 0..HALF {
                zr[n][f] = x[2 * n] * h.win[2 * n];
                zi[n][f] = x[2 * n + 1] * h.win[2 * n + 1];
            }
        }
        h.fft.rfft(&mut zr, &mut zi, &mut sr, &mut si);
        // the output's: the source's phase turned by the head's, mixed with noise
        let (hm, rest) = hd.split_at(BINS);
        let (hr, rest) = rest.split_at(BINS);
        let (hi, ha) = rest.split_at(BINS);
        for b in 0..BINS {
            let (hm, crs, cis, ha, srb, sib) = (&hm[b], &hr[b], &hi[b], &ha[b], &sr[b], &si[b]);
            let (yrb, yib) = (&mut yr[b], &mut yi[b]);
            for f in 0..L {
                let m = exp_fast(hm[f].min(8.0));
                let (cr, ci) = (crs[f], cis[f]);
                let nrm = (cr * cr + ci * ci).sqrt().max(1e-6);
                let a = 1.0 / (1.0 + exp_fast(-ha[f]));
                let mag = (srb[f] * srb[f] + sib[f] * sib[f]).sqrt();
                let hh = ((1.0 - a) * (mag / (mag + 1.0))).clamp(1e-4, 1.0 - 1e-4);
                let (sh, sn) = (hh.sqrt(), (1.0 - hh).sqrt());
                let inv = 1.0 / mag.max(1e-6);
                let (pr, pi) = (srb[f] * inv, sib[f] * inv);
                let (rr, ri) = (cr / nrm, ci / nrm);
                let (hr, hi) = (rr * pr - ri * pi, rr * pi + ri * pr);
                let (us, uc) = sincos_fast(noise_phase(((t0 + f) * BINS + b) as u32));
                yrb[f] = m * (sh * hr + sn * uc);
                yib[f] = m * (sh * hi + sn * us);
            }
        }
        h.fft.irfft(&yr, &yi, &mut zr, &mut zi);
        let s = 1.0 / HALF as f32;
        for f in 0..nf {
            let mut x = [0.0f32; NFFT];
            for n in 0..HALF {
                x[2 * n] = zr[n][f] * s;
                x[2 * n + 1] = zi[n][f] * s;
            }
            let o = &mut acc[(t0 + f) * H2..(t0 + f) * H2 + NFFT];
            for n in 0..NFFT {
                o[n] += x[n] * h.win[n];
            }
        }
        // later frames add only past here: everything before is final. Normalize by the summed squared window (exact
        // at the edges), drop the HALF padding
        let upto = if t0 + L >= t2 { HALF + len } else { ((t0 + L) * H2).min(HALF + len) };
        chunk.clear();
        while done < upto {
            let (q, r) = (done / H2, done % H2);
            let n = (H2 - r).min(upto - done);
            let mut env = h.env;
            if q + 1 < OVER || q >= t2 {
                for (r, e) in env.iter_mut().enumerate() {
                    *e = ((q + 1).saturating_sub(OVER)..=q.min(t2 - 1)).fold(0.0, |e, t| e + h.win[(q - t) * H2 + r] * h.win[(q - t) * H2 + r]);
                }
            }
            chunk.extend(acc[done..done + n].iter().zip(&env[r..r + n]).map(|(&a, &env)| {
                let y = if env > 1e-11 { a / env } else { a };
                roundf(y.clamp(-1.0, 1.0) * 32767.0) as i16
            }));
            done += n;
        }
        if !chunk.is_empty() {
            emit(&chunk);
        }
    }
}

// project goes in as a closure: it takes on the features of the function around it, a plain `project` wouldn't
pub unsafe fn render_portable(h: &Head, line: &Line, emit: &mut dyn FnMut(&[i16])) {
    render::<8>(h, line, emit, |p, x, out| project(p, x, out))
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx")]
pub unsafe fn render_avx(h: &Head, line: &Line, emit: &mut dyn FnMut(&[i16])) {
    render::<8>(h, line, emit, |p, x, out| project(p, x, out))
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2")]
pub unsafe fn render_avx2(h: &Head, line: &Line, emit: &mut dyn FnMut(&[i16])) {
    render::<8>(h, line, emit, |p, x, out| project(p, x, out))
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx512f")]
pub unsafe fn render_avx512(h: &Head, line: &Line, emit: &mut dyn FnMut(&[i16])) {
    render::<16>(h, line, emit, |p, x, out| project_avx512(p, x, out))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Every version this machine can run gives the portable one's samples, from the shortest line up (3 frames: the window mirrors
    /// half its length at the ends).
    #[test]
    fn versions_are_bit_exact() {
        let mut versions: Vec<(&str, Render)> = vec![];
        #[cfg(target_arch = "x86_64")]
        {
            if std::arch::is_x86_feature_detected!("avx") {
                versions.push(("avx", render_avx));
            }
            if std::arch::is_x86_feature_detected!("avx2") {
                versions.push(("avx2", render_avx2));
            }
            if std::arch::is_x86_feature_detected!("avx512f") {
                versions.push(("avx512", render_avx512));
            }
        }
        let mut s = 1u32;
        let mut rnd = |n: usize, scale: f32| -> Vec<f32> {
            let mut next = || {
                s = s.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
                (s >> 8) as f32 / (1 << 23) as f32 - 1.0
            };
            (0..n).map(|_| next() * scale).collect()
        };
        const RANK: usize = 96;
        let mut i8s = |n: usize| -> Vec<i8> { rnd(n, 127.0).iter().map(|&v| v as i8).collect() };
        let (down, low, full) = (i8s(RANK * CH), i8s(OUT * RANK), i8s(OUT * CH));
        let mut head = |down: Option<(&[i8], Vec<f32>)>, hq: &[i8]| Head::new(&rnd(CH * 3, 0.5), rnd(CH, 0.1), down, hq, rnd(OUT, 1e-3), rnd(OUT, 1.0));
        let heads = [head(Some((&down, vec![1e-3; RANK])), &low), head(None, &full)];
        for h in &heads {
            for t in (3..=20).chain([37]) {
                let t2 = 2 * (t - 1) + 1;
                let dec = rnd(t * CH, 1.0);
                let f0: Vec<f64> = rnd(t2, 150.0).iter().map(|&v| 250.0 + v as f64).collect();
                let vf: Vec<f64> = rnd(t2, 0.5).iter().map(|&v| 0.5 + v as f64).collect();
                let run = |f: Render| {
                    let mut out = vec![];
                    unsafe { f(h, &Line { dec: &dec, f0: &f0, vf: &vf }, &mut |c| out.extend_from_slice(c)) };
                    out
                };
                let want = run(render_portable);
                assert_eq!(want.len(), (t - 1) * HOP);
                assert!(want.iter().any(|&v| v != 0));
                for &(name, f) in &versions {
                    assert!(run(f) == want, "{name}, {t} frames");
                }
            }
        }
    }
}
