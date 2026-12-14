//! The engine's hot inner loops, in one place, picked per machine at first use: the optimization hook.
//!
//! native.rs (F0Net, the decoder: most of the CPU time) calls these instead of looping itself. Each kernel has a
//! portable version, which is the reference, and may have versions for particular instruction sets, chosen at run time
//! by CPU feature detection (so one binary runs everywhere). `GLADOS_KERNEL=portable|avx|avx2|avx512` forces a choice (the
//! bench uses it to make the golden reference). On aarch64 the default set is `neon`: register-blocked dense layers with
//! fused multiply-adds (not bit-exact, like avx2+fma), the portable head, and webtts's vector copies of PhonemeNet and
//! TuneGRU (phonx.rs, tunex.rs, bit-exact) in place of the board's.
//!
//! Adding a version for a machine (optimize/PROMPT.md walks an agent through it): write it here behind the right
//! `cfg(target_arch)` and `#[target_feature]`, add it to `pick()`, and check it with `glados-bench --golden` (SNR
//! against the portable kernels' output) and for speed. Versions that only reorder the arithmetic the same way as the
//! portable one are bit-exact; FMA or reassociation changes the last bits (the bench reports how much).

use crate::head;
use std::sync::OnceLock;

/// y_q[k] += a[q] * w[k] for the 4 frames q of a dense layer's 4-frame pass (all slices w.len() long).
pub type Axpy4 = unsafe fn(&mut [f32], &mut [f32], &mut [f32], &mut [f32], [f32; 4], &[f32]);

macro_rules! axpy4_body {
    ($y0:ident, $y1:ident, $y2:ident, $y3:ident, $a:ident, $w:ident, $mac:expr) => {{
        let n = $w.len();
        let (y0, y1, y2, y3) = (&mut $y0[..n], &mut $y1[..n], &mut $y2[..n], &mut $y3[..n]);
        let mac = $mac;
        for k in 0..n {
            let w = $w[k];
            y0[k] = mac(y0[k], $a[0], w);
            y1[k] = mac(y1[k], $a[1], w);
            y2[k] = mac(y2[k], $a[2], w);
            y3[k] = mac(y3[k], $a[3], w);
        }
    }};
}

/// The reference: one multiply and one add per term, in input-channel order (bit-exact with the old loops).
unsafe fn axpy4_portable(y0: &mut [f32], y1: &mut [f32], y2: &mut [f32], y3: &mut [f32], a: [f32; 4], w: &[f32]) {
    axpy4_body!(y0, y1, y2, y3, a, w, |y: f32, a: f32, w: f32| y + a * w)
}

/// The same arithmetic, compiled for AVX (8-wide; still bit-exact).
#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx")]
unsafe fn axpy4_avx(y0: &mut [f32], y1: &mut [f32], y2: &mut [f32], y3: &mut [f32], a: [f32; 4], w: &[f32]) {
    axpy4_body!(y0, y1, y2, y3, a, w, |y: f32, a: f32, w: f32| y + a * w)
}

/// AVX2 + FMA: fused multiply-add (one rounding instead of two: not bit-exact, ~1e-7 relative per term).
#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,fma")]
unsafe fn axpy4_avx2(y0: &mut [f32], y1: &mut [f32], y2: &mut [f32], y3: &mut [f32], a: [f32; 4], w: &[f32]) {
    axpy4_body!(y0, y1, y2, y3, a, w, |y: f32, a: f32, w: f32| a.mul_add(w, y))
}

/// Whole-layer kernels, for instruction sets where axpy4's one weight row at a time leaves too much speed behind (it
/// loads and stores every accumulator once per input channel). native.rs uses them in place of its own loops when a
/// machine has them, and then keeps its dense weights packed in tiles (`pack_dense`).
#[derive(Clone, Copy)]
pub struct Conv {
    /// y[f] += x[f] * W for one tap of a dense layer: y [n][co], x [n][ci], W from pack_dense.
    dense: unsafe fn(y: &mut [f32], x: &[f32], w: &[f32], ci: usize, co: usize),
    /// y += x * w, elementwise.
    muladd: unsafe fn(y: &mut [f32], x: &[f32], w: &[f32]),
    /// y += x0 * w0 + x1 * w1 + x2 * w2, elementwise, added in that order (a 3-tap depthwise frame).
    muladd3: unsafe fn(y: &mut [f32], x: [&[f32]; 3], w: [&[f32]; 3]),
    /// Leaky ReLU, slope 0.1.
    leaky: unsafe fn(&mut [f32]),
}

/// Floats per vector, and output channels per tile, of the packed dense weights.
const VEC: usize = 16;
const TILE: usize = 3 * VEC;

/// Floats one tap's packed weights take.
pub fn packed_len(ci: usize, co: usize) -> usize {
    ci * co.next_multiple_of(VEC)
}

/// One tap's dense weights, [ci][co] -> tiles of up to TILE output channels, each [ci][width]: a tile is read front to
/// back. The last tile is as wide as the channels left, rounded up to whole vectors and zero padded.
pub fn pack_dense(w: &[f32], ci: usize, co: usize) -> Vec<f32> {
    assert_eq!(w.len(), ci * co);
    let mut out = Vec::with_capacity(packed_len(ci, co));
    for c0 in (0..co).step_by(TILE) {
        let n = TILE.min(co - c0);
        for row in w.chunks_exact(co) {
            out.extend_from_slice(&row[c0..c0 + n]);
            out.resize(out.len() + n.next_multiple_of(VEC) - n, 0.0);
        }
    }
    out
}

impl Conv {
    // the kernels only use features pick() checked for; the asserts are what their pointer arithmetic relies on
    pub fn dense(&self, y: &mut [f32], x: &[f32], w: &[f32], ci: usize, co: usize) {
        assert!(ci > 0 && co > 0 && x.len() % ci == 0 && y.len() == x.len() / ci * co && w.len() == packed_len(ci, co));
        unsafe { (self.dense)(y, x, w, ci, co) }
    }
    pub fn muladd(&self, y: &mut [f32], x: &[f32], w: &[f32]) {
        assert!(x.len() == y.len() && w.len() == y.len());
        unsafe { (self.muladd)(y, x, w) }
    }
    pub fn muladd3(&self, y: &mut [f32], x: [&[f32]; 3], w: [&[f32]; 3]) {
        assert!(x.iter().chain(&w).all(|s| s.len() == y.len()));
        unsafe { (self.muladd3)(y, x, w) }
    }
    pub fn leaky(&self, y: &mut [f32]) {
        unsafe { (self.leaky)(y) }
    }
}

/// AVX-512F: the dense layer as a register-blocked matrix product. A tile of 8 frames x 48 output channels stays in 24
/// registers over all the input channels (3 more hold the weights, 1 the input). Each output still adds its terms in
/// input-channel order with fused multiply-adds, so the arithmetic is the AVX2+FMA version's.
#[cfg(target_arch = "x86_64")]
mod avx512 {
    use super::{Conv, TILE, VEC};
    use std::arch::x86_64::*;

    pub const CONV: Conv = Conv { dense, muladd, muladd3, leaky };
    const FRAMES: usize = 8;

    /// The lanes of the last vector of n > 0 floats.
    #[inline(always)]
    fn tail(n: usize) -> __mmask16 {
        0xffff >> (VEC - 1 - (n - 1) % VEC)
    }

    /// NF frames by NV vectors of output channels; `last` masks the last vector.
    #[inline]
    #[target_feature(enable = "avx512f")]
    unsafe fn tile<const NF: usize, const NV: usize>(y: *mut f32, x: *const f32, w: *const f32, ci: usize, co: usize, last: __mmask16) {
        let mask = |v: usize| if v + 1 == NV { last } else { 0xffff };
        let mut acc = [[_mm512_setzero_ps(); NV]; NF];
        for f in 0..NF {
            for v in 0..NV {
                acc[f][v] = _mm512_maskz_loadu_ps(mask(v), y.add(f * co + v * VEC));
            }
        }
        for i in 0..ci {
            let mut wr = [_mm512_setzero_ps(); NV];
            for v in 0..NV {
                wr[v] = _mm512_loadu_ps(w.add((i * NV + v) * VEC));
            }
            for f in 0..NF {
                let a = _mm512_set1_ps(*x.add(f * ci + i));
                for v in 0..NV {
                    acc[f][v] = _mm512_fmadd_ps(a, wr[v], acc[f][v]);
                }
            }
        }
        for f in 0..NF {
            for v in 0..NV {
                _mm512_mask_storeu_ps(y.add(f * co + v * VEC), mask(v), acc[f][v]);
            }
        }
    }

    #[target_feature(enable = "avx512f")]
    unsafe fn frames<const NF: usize>(y: *mut f32, x: *const f32, w: *const f32, ci: usize, co: usize) {
        for c0 in (0..co).step_by(TILE) {
            let n = TILE.min(co - c0);
            let (y, w) = (y.add(c0), w.add(c0 * ci));
            match n.div_ceil(VEC) {
                3 => tile::<NF, 3>(y, x, w, ci, co, tail(n)),
                2 => tile::<NF, 2>(y, x, w, ci, co, tail(n)),
                _ => tile::<NF, 1>(y, x, w, ci, co, tail(n)),
            }
        }
    }

    #[target_feature(enable = "avx512f")]
    unsafe fn dense(y: &mut [f32], x: &[f32], w: &[f32], ci: usize, co: usize) {
        let n = x.len() / ci;
        for f in (0..n).step_by(FRAMES) {
            let (y, x, w) = (y.as_mut_ptr().add(f * co), x.as_ptr().add(f * ci), w.as_ptr());
            match n - f {
                1 => frames::<1>(y, x, w, ci, co),
                2 => frames::<2>(y, x, w, ci, co),
                3 => frames::<3>(y, x, w, ci, co),
                4 => frames::<4>(y, x, w, ci, co),
                5 => frames::<5>(y, x, w, ci, co),
                6 => frames::<6>(y, x, w, ci, co),
                7 => frames::<7>(y, x, w, ci, co),
                _ => frames::<FRAMES>(y, x, w, ci, co),
            }
        }
    }

    // elementwise: plain loops, which the compiler vectorizes (512 bits wide when the build's target CPU prefers it)
    #[target_feature(enable = "avx512f")]
    unsafe fn muladd(y: &mut [f32], x: &[f32], w: &[f32]) {
        for ((y, &x), &w) in y.iter_mut().zip(x).zip(w) {
            *y = x.mul_add(w, *y);
        }
    }

    #[target_feature(enable = "avx512f")]
    unsafe fn muladd3(y: &mut [f32], x: [&[f32]; 3], w: [&[f32]; 3]) {
        let n = y.len();
        let ([x0, x1, x2], [w0, w1, w2]) = (x.map(|s| &s[..n]), w.map(|s| &s[..n]));
        for k in 0..n {
            y[k] = x2[k].mul_add(w2[k], x1[k].mul_add(w1[k], x0[k].mul_add(w0[k], y[k])));
        }
    }

    #[target_feature(enable = "avx512f")]
    unsafe fn leaky(y: &mut [f32]) {
        for v in y {
            *v = if *v < 0.0 { *v * 0.1 } else { *v };
        }
    }
}

/// PR #23's register-blocked dense layer in 256-bit vectors. A block of NF frames x 16 output channels (2 ymm each)
/// stays in 12 registers over all the input channels; within a pack_dense tile the 16-column chunks are walked in turn.
/// Each output adds its terms in input-channel order with `$mac` (and the elementwise kernels with `$smac`).
#[cfg(target_arch = "x86_64")]
macro_rules! ymm_conv {
    ($name:ident, $feat:literal, $mac:expr, $smac:expr) => {
        mod $name {
        use crate::kern::{Conv, TILE, VEC};
        use std::arch::x86_64::*;

        pub const CONV: Conv = Conv { dense, muladd, muladd3, leaky };
        const FRAMES: usize = 6;
        const V: usize = 8;
        const CH: usize = 2 * V;

        #[inline(always)]
        unsafe fn lanes(n: usize) -> __m256i {
            let i = _mm256_setr_epi32(0, 1, 2, 3, 4, 5, 6, 7);
            // lanes < n: compare in two halves (AVX1 has no 256-bit integer compare)
            let nn = _mm_set1_epi32(n as i32);
            let lo = _mm_cmplt_epi32(_mm256_castsi256_si128(i), nn);
            let hi = _mm_cmplt_epi32(_mm256_extractf128_si256(i, 1), nn);
            _mm256_insertf128_si256(_mm256_castsi128_si256(lo), hi, 1)
        }

        /// NF frames x NV vectors of output channels; the last vector has `nlast` valid lanes. `ws` is the packed row stride.
        #[inline]
        #[target_feature(enable = $feat)]
        unsafe fn chunk<const NF: usize, const NV: usize>(y: *mut f32, x: *const f32, w: *const f32, ci: usize, co: usize, ws: usize, nlast: usize) {
            let m = lanes(nlast);
            let full = nlast == V;
            let mut acc = [[_mm256_setzero_ps(); NV]; NF];
            for f in 0..NF {
                for v in 0..NV {
                    let p = y.add(f * co + v * V);
                    acc[f][v] = if v + 1 == NV && !full { _mm256_maskload_ps(p, m) } else { _mm256_loadu_ps(p) };
                }
            }
            for i in 0..ci {
                let mut wr = [_mm256_setzero_ps(); NV];
                for v in 0..NV {
                    wr[v] = _mm256_loadu_ps(w.add(i * ws + v * V));
                }
                for f in 0..NF {
                    let a = _mm256_broadcast_ss(&*x.add(f * ci + i));
                    for v in 0..NV {
                        acc[f][v] = $mac(a, wr[v], acc[f][v]);
                    }
                }
            }
            for f in 0..NF {
                for v in 0..NV {
                    let p = y.add(f * co + v * V);
                    if v + 1 == NV && !full { _mm256_maskstore_ps(p, m, acc[f][v]) } else { _mm256_storeu_ps(p, acc[f][v]) }
                }
            }
        }

        #[target_feature(enable = $feat)]
        unsafe fn frames<const NF: usize>(y: *mut f32, x: *const f32, w: *const f32, ci: usize, co: usize) {
            for c0 in (0..co).step_by(TILE) {
                let n = TILE.min(co - c0);
                let ws = n.next_multiple_of(VEC);
                let wt = w.add(c0 * ci);
                for cc in (0..n).step_by(CH) {
                    let m = CH.min(n - cc);
                    let (y, w) = (y.add(c0 + cc), wt.add(cc));
                    if m > V {
                        chunk::<NF, 2>(y, x, w, ci, co, ws, m - V)
                    } else {
                        chunk::<NF, 1>(y, x, w, ci, co, ws, m)
                    }
                }
            }
        }

        #[target_feature(enable = $feat)]
        unsafe fn dense(y: &mut [f32], x: &[f32], w: &[f32], ci: usize, co: usize) {
            let n = x.len() / ci;
            for f in (0..n).step_by(FRAMES) {
                let (y, x, w) = (y.as_mut_ptr().add(f * co), x.as_ptr().add(f * ci), w.as_ptr());
                match n - f {
                    1 => frames::<1>(y, x, w, ci, co),
                    2 => frames::<2>(y, x, w, ci, co),
                    3 => frames::<3>(y, x, w, ci, co),
                    4 => frames::<4>(y, x, w, ci, co),
                    5 => frames::<5>(y, x, w, ci, co),
                    _ => frames::<FRAMES>(y, x, w, ci, co),
                }
            }
        }

        #[target_feature(enable = $feat)]
        unsafe fn muladd(y: &mut [f32], x: &[f32], w: &[f32]) {
            for ((y, &x), &w) in y.iter_mut().zip(x).zip(w) {
                *y = $smac(x, w, *y);
            }
        }

        #[target_feature(enable = $feat)]
        unsafe fn muladd3(y: &mut [f32], x: [&[f32]; 3], w: [&[f32]; 3]) {
            let n = y.len();
            let ([x0, x1, x2], [w0, w1, w2]) = (x.map(|s| &s[..n]), w.map(|s| &s[..n]));
            for k in 0..n {
                y[k] = $smac(x2[k], w2[k], $smac(x1[k], w1[k], $smac(x0[k], w0[k], y[k])));
            }
        }

        #[target_feature(enable = $feat)]
        unsafe fn leaky(y: &mut [f32]) {
            for v in y {
                *v = if *v < 0.0 { *v * 0.1 } else { *v };
            }
        }

        }
    };
}

// AVX (no FMA, no AVX2): a separate multiply and add, as the portable loop does: bit-exact.
#[cfg(target_arch = "x86_64")]
ymm_conv!(avx, "avx", |a, w, y| _mm256_add_ps(y, _mm256_mul_ps(a, w)), |x: f32, w: f32, y: f32| y + x * w);
// AVX2 + FMA: fused multiply-add, the arithmetic of axpy4_avx2 (not bit-exact).
#[cfg(target_arch = "x86_64")]
ymm_conv!(avx2, "avx2,fma", |a, w, y| _mm256_fmadd_ps(a, w, y), |x: f32, w: f32, y: f32| x.mul_add(w, y));

/// NEON (every aarch64 CPU): PR #23's register-blocked dense layer in 128-bit vectors. A block of 6 frames x 16 output
/// channels stays in 24 of the 32 q registers over all the input channels (4 more hold the weights, 1 the input);
/// within a pack_dense tile the 16-column chunks are walked in turn. Fused multiply-adds (fmla), as the AVX2 set uses:
/// each output adds its terms in input-channel order, but with one rounding per term, so not bit-exact.
#[cfg(target_arch = "aarch64")]
mod neon {
    use super::{Conv, TILE, VEC};
    use std::arch::aarch64::*;

    pub const CONV: Conv = Conv { dense, muladd, muladd3, leaky };
    const FRAMES: usize = 6;
    const V: usize = 4;
    const CH: usize = 4 * V;

    /// n of 4 lanes from p (the rest zero); the last vector of a row may be short, and nothing past it may be touched
    #[inline(always)]
    unsafe fn ld(p: *const f32, n: usize) -> float32x4_t {
        if n == V {
            vld1q_f32(p)
        } else {
            let mut t = [0.0f32; V];
            core::ptr::copy_nonoverlapping(p, t.as_mut_ptr(), n);
            vld1q_f32(t.as_ptr())
        }
    }

    #[inline(always)]
    unsafe fn st(p: *mut f32, n: usize, v: float32x4_t) {
        if n == V {
            vst1q_f32(p, v)
        } else {
            let mut t = [0.0f32; V];
            vst1q_f32(t.as_mut_ptr(), v);
            core::ptr::copy_nonoverlapping(t.as_ptr(), p, n);
        }
    }

    /// NF frames x NV vectors of output channels; the last vector has `nlast` lanes. `ws` is the packed row stride.
    #[inline(always)]
    unsafe fn chunk<const NF: usize, const NV: usize>(y: *mut f32, x: *const f32, w: *const f32, ci: usize, co: usize, ws: usize, nlast: usize) {
        let n = |v: usize| if v + 1 == NV { nlast } else { V };
        let mut acc = [[vdupq_n_f32(0.0); NV]; NF];
        for f in 0..NF {
            for v in 0..NV {
                acc[f][v] = ld(y.add(f * co + v * V), n(v));
            }
        }
        for i in 0..ci {
            let mut wr = [vdupq_n_f32(0.0); NV];
            for v in 0..NV {
                // the packed rows are padded to whole 16-column chunks: a full load is always inside them
                wr[v] = vld1q_f32(w.add(i * ws + v * V));
            }
            for f in 0..NF {
                let a = vld1q_dup_f32(x.add(f * ci + i));
                for v in 0..NV {
                    acc[f][v] = vfmaq_f32(acc[f][v], a, wr[v]);
                }
            }
        }
        for f in 0..NF {
            for v in 0..NV {
                st(y.add(f * co + v * V), n(v), acc[f][v]);
            }
        }
    }

    unsafe fn frames<const NF: usize>(y: *mut f32, x: *const f32, w: *const f32, ci: usize, co: usize) {
        for c0 in (0..co).step_by(TILE) {
            let n = TILE.min(co - c0);
            let ws = n.next_multiple_of(VEC);
            let wt = w.add(c0 * ci);
            for cc in (0..n).step_by(CH) {
                let m = CH.min(n - cc);
                let nv = m.div_ceil(V);
                let nlast = m - (nv - 1) * V;
                let (y, w) = (y.add(c0 + cc), wt.add(cc));
                match nv {
                    4 => chunk::<NF, 4>(y, x, w, ci, co, ws, nlast),
                    3 => chunk::<NF, 3>(y, x, w, ci, co, ws, nlast),
                    2 => chunk::<NF, 2>(y, x, w, ci, co, ws, nlast),
                    _ => chunk::<NF, 1>(y, x, w, ci, co, ws, nlast),
                }
            }
        }
    }

    unsafe fn dense(y: &mut [f32], x: &[f32], w: &[f32], ci: usize, co: usize) {
        let n = x.len() / ci;
        for f in (0..n).step_by(FRAMES) {
            let (y, x, w) = (y.as_mut_ptr().add(f * co), x.as_ptr().add(f * ci), w.as_ptr());
            match n - f {
                1 => frames::<1>(y, x, w, ci, co),
                2 => frames::<2>(y, x, w, ci, co),
                3 => frames::<3>(y, x, w, ci, co),
                4 => frames::<4>(y, x, w, ci, co),
                5 => frames::<5>(y, x, w, ci, co),
                _ => frames::<FRAMES>(y, x, w, ci, co),
            }
        }
    }

    // elementwise: plain loops, which the compiler vectorizes; mul_add is one fmla on aarch64
    unsafe fn muladd(y: &mut [f32], x: &[f32], w: &[f32]) {
        for ((y, &x), &w) in y.iter_mut().zip(x).zip(w) {
            *y = x.mul_add(w, *y);
        }
    }

    unsafe fn muladd3(y: &mut [f32], x: [&[f32]; 3], w: [&[f32]; 3]) {
        let n = y.len();
        let ([x0, x1, x2], [w0, w1, w2]) = (x.map(|s| &s[..n]), w.map(|s| &s[..n]));
        for k in 0..n {
            y[k] = x2[k].mul_add(w2[k], x1[k].mul_add(w1[k], x0[k].mul_add(w0[k], y[k])));
        }
    }

    unsafe fn leaky(y: &mut [f32]) {
        for v in y {
            *v = if *v < 0.0 { *v * 0.1 } else { *v };
        }
    }
}

pub struct Kernels {
    pub name: &'static str,
    pub axpy4: Axpy4,
    pub conv: Option<Conv>,
    render: head::Render,
}

impl Kernels {
    pub fn render(&self, h: &head::Head, line: &head::Line, emit: &mut dyn FnMut(&[i16])) {
        // pick() checked for the features it uses
        unsafe { (self.render)(h, line, emit) }
    }
}

fn pick() -> Kernels {
    let want = std::env::var("GLADOS_KERNEL").unwrap_or_default();
    let portable = Kernels { name: "portable", axpy4: axpy4_portable, conv: None, render: head::render_portable };
    if want == "portable" {
        return portable;
    }
    #[cfg(target_arch = "x86_64")]
    {
        let avx2 = std::arch::is_x86_feature_detected!("avx2") && std::arch::is_x86_feature_detected!("fma");
        let avx = std::arch::is_x86_feature_detected!("avx");
        let avx512 = avx2 && std::arch::is_x86_feature_detected!("avx512f");
        if avx512 && (want.is_empty() || want == "avx512") {
            return Kernels { name: "avx512", axpy4: axpy4_avx2, conv: Some(avx512::CONV), render: head::render_avx512 };
        }
        if avx2 && (want.is_empty() || want == "avx2" || want == "avx512") {
            return Kernels { name: "avx2+fma", axpy4: axpy4_avx2, conv: Some(avx2::CONV), render: head::render_avx2 };
        }
        if avx && (want.is_empty() || want == "avx" || want == "avx2" || want == "avx512") {
            return Kernels { name: "avx", axpy4: axpy4_avx, conv: Some(avx::CONV), render: head::render_avx };
        }
    }
    // NEON is part of every aarch64 CPU: no detection
    #[cfg(target_arch = "aarch64")]
    if want.is_empty() || want == "neon" {
        return Kernels { name: "neon", conv: Some(neon::CONV), ..portable };
    }
    portable
}

/// The kernels for this machine (chosen once).
pub fn get() -> &'static Kernels {
    static K: OnceLock<Kernels> = OnceLock::new();
    K.get_or_init(pick)
}

#[inline]
pub fn axpy4(y0: &mut [f32], y1: &mut [f32], y2: &mut [f32], y3: &mut [f32], a: [f32; 4], w: &[f32]) {
    // the kernels only use features pick() checked for
    unsafe { (get().axpy4)(y0, y1, y2, y3, a, w) }
}
