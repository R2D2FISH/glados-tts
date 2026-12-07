//! The engine's hot inner loops, in one place, picked per machine at first use: the optimization hook.
//!
//! native.rs (F0Net, the decoder: most of the CPU time) calls these instead of looping itself. Each kernel has a
//! portable version, which is the reference, and may have versions for particular instruction sets, chosen at run time
//! by CPU feature detection (so one binary runs everywhere). `GLADOS_KERNEL=portable|avx|avx2` forces a choice (the
//! bench uses it to make the golden reference).
//!
//! Adding a version for a machine (optimize/PROMPT.md walks an agent through it): write it here behind the right
//! `cfg(target_arch)` and `#[target_feature]`, add it to `pick()`, and check it with `glados-bench --golden` (SNR
//! against the portable kernels' output) and for speed. Versions that only reorder the arithmetic the same way as the
//! portable one are bit-exact; FMA or reassociation changes the last bits (the bench reports how much).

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

pub struct Kernels {
    pub name: &'static str,
    pub axpy4: Axpy4,
}

fn pick() -> Kernels {
    let want = std::env::var("GLADOS_KERNEL").unwrap_or_default();
    let portable = Kernels { name: "portable", axpy4: axpy4_portable };
    if want == "portable" {
        return portable;
    }
    #[cfg(target_arch = "x86_64")]
    {
        let avx2 = std::arch::is_x86_feature_detected!("avx2") && std::arch::is_x86_feature_detected!("fma");
        let avx = std::arch::is_x86_feature_detected!("avx");
        if avx2 && (want.is_empty() || want == "avx2") {
            return Kernels { name: "avx2+fma", axpy4: axpy4_avx2 };
        }
        if avx && (want.is_empty() || want == "avx" || want == "avx2") {
            return Kernels { name: "avx", axpy4: axpy4_avx };
        }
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
