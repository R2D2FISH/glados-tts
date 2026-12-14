//! TuneGRU for webtts on x86 and aarch64: a copy of ttsrun's pitch.rs TuneG (the board's) with its matrices transposed at load,
//! so each matrix-vector product runs across the outputs (and vectorizes) instead of along each output's dot product.
//! Every output still adds its terms from 0 in input order and then the bias, as pitch.rs's `dot(..) + b` does: the
//! same bits. pitch.rs stays the reference (the portable kernel set runs it); like phonx.rs, a change to its
//! arithmetic has to be made here too (`tests::matches_pitch`, `glados-bench --golden`).

const N_FEAT: usize = 6;

pub struct TuneX {
    ch: usize,
    look: usize,
    p: usize,
    max_corr: f32,
    a440: f32,
    cents: f32,
    zp: f32,
    dq: Vec<f32>,
    w_in: Vec<f32>, // [p + N_FEAT][ch], transposed
    b_in: Vec<f32>,
    ln_w: Vec<f32>,
    ln_b: Vec<f32>,
    w_ih: Vec<f32>, // [ch][3 ch], transposed
    b_ih: Vec<f32>,
    w_hh: Vec<f32>, // [ch][3 ch], transposed
    b_hh: Vec<f32>,
    w_out: Vec<f32>,
    b_out: f32,
    run: Run,
}

type Run = unsafe fn(&TuneX, &mut dyn FnMut(usize, &mut [u8]), &mut [f32], usize);

fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}

/// [n_out][n_in] -> [n_in][n_out]
fn transpose(w: &[f32], n_out: usize, n_in: usize) -> Vec<f32> {
    (0..n_in * n_out).map(|i| w[(i % n_out) * n_in + i / n_out]).collect()
}

/// y[o] = (sum over k of w[o][k] * x[k], from 0 in k order) + b[o], with wt = w transposed
#[inline(always)]
fn lin(wt: &[f32], x: &[f32], b: &[f32], y: &mut [f32]) {
    let n = y.len();
    y.fill(0.0);
    for (row, &xk) in wt.chunks_exact(n).zip(x) {
        for (y, &w) in y.iter_mut().zip(row) {
            *y += w * xk;
        }
    }
    for (y, &b) in y.iter_mut().zip(b) {
        *y += b;
    }
}

#[inline(always)]
fn sigmoid(a: f32) -> f32 {
    1.0 / (1.0 + libm::expf(-a))
}

impl TuneX {
    /// TUNEG.BIN (pitch_ref.write_tune), as pitch.rs reads it; None without the kernels for it (see phonx::pick).
    pub fn parse(b: &[u8]) -> Option<TuneX> {
        let run = pick()?;
        Some(Self::parse_with(b, run))
    }

    fn parse_with(b: &[u8], run: Run) -> TuneX {
        assert_eq!(u32_at(b, 0), 0x474E5554, "TUNG magic");
        let (ch, look, p) = (u32_at(b, 4), u32_at(b, 8), u32_at(b, 12));
        let mut o = 16;
        let mut take = |n: usize| -> Vec<f32> {
            let v = (0..n).map(|i| f32::from_le_bytes(b[o + 4 * i..o + 4 * i + 4].try_into().unwrap())).collect();
            o += 4 * n;
            v
        };
        let k = take(4);
        let ni = p + N_FEAT;
        let (dq, w_in, b_in, ln_w, ln_b) = (take(p), take(ch * ni), take(ch), take(ch), take(ch));
        let (w_ih, b_ih, w_hh, b_hh, w_out, b_out) = (take(3 * ch * ch), take(3 * ch), take(3 * ch * ch), take(3 * ch), take(ch), take(1)[0]);
        assert_eq!(o, b.len(), "TUNEG size");
        TuneX {
            ch, look, p, max_corr: k[0], a440: k[1], cents: k[2], zp: k[3], dq,
            w_in: transpose(&w_in, ch, ni), b_in, ln_w, ln_b,
            w_ih: transpose(&w_ih, 3 * ch, ch), b_ih, w_hh: transpose(&w_hh, 3 * ch, ch), b_hh, w_out, b_out, run,
        }
    }

    /// pitch.rs's TuneG::tune
    pub fn tune(&self, codes: &mut dyn FnMut(usize, &mut [u8]), f0e: &mut [f32], t: usize) {
        // run is one of pick()'s, which checked the CPU for its features
        unsafe { (self.run)(self, codes, f0e, t) }
    }
}

#[inline(always)]
fn tune_body(s: &TuneX, codes: &mut dyn FnMut(usize, &mut [u8]), f0e: &mut [f32], t: usize) {
    let (ch, p, ni) = (s.ch, s.p, s.p + N_FEAT);
    let (mut u, mut x, mut h) = (vec![0.0f32; ni], vec![0.0f32; ch], vec![0.0f32; ch]);
    let (mut gi, mut gh) = (vec![0.0f32; 3 * ch], vec![0.0f32; 3 * ch]);
    let mut q = vec![0u8; p];
    let mut prev = 0.0f32; // the frame before's (untuned) cents
    for j in 0..t + s.look {
        // input projection (zero past the line's end: the lookahead's padding)
        if j < t {
            let v = f0e[t + j] > 0.0;
            let c = if v { (f0e[j] - s.a440) * s.cents } else { 0.0 };
            let ph = 2.0 * core::f32::consts::PI * c / 100.0;
            let d = if j == 0 { 0.0 } else { (c - prev).clamp(-200.0, 200.0) / 100.0 };
            prev = c;
            codes(j, &mut q);
            for (k, uk) in u[..p].iter_mut().enumerate() {
                *uk = (q[k] as f32 - s.zp) * s.dq[k];
            }
            u[p..ni].copy_from_slice(&[c / 1200.0, libm::sinf(ph), libm::cosf(ph), if v { 1.0 } else { 0.0 }, f0e[2 * t + j], d]);
            lin(&s.w_in, &u, &s.b_in, &mut x);
        } else {
            x.fill(0.0);
        }
        // LayerNorm
        let mu = x.iter().sum::<f32>() / ch as f32;
        let var = x.iter().map(|v| (v - mu) * (v - mu)).sum::<f32>() / ch as f32;
        let sd = libm::sqrtf(var + 1e-5);
        for o in 0..ch {
            x[o] = (x[o] - mu) / sd * s.ln_w[o] + s.ln_b[o];
        }
        // GRU step
        lin(&s.w_ih, &x, &s.b_ih, &mut gi);
        lin(&s.w_hh, &h, &s.b_hh, &mut gh);
        for o in 0..ch {
            let r = sigmoid(gi[o] + gh[o]);
            let z = sigmoid(gi[ch + o] + gh[ch + o]);
            let n = libm::tanhf(gi[2 * ch + o] + r * gh[2 * ch + o]);
            h[o] = (1.0 - z) * n + z * h[o];
        }
        // output for frame j - look: bounded cents -> log F0 (voiced frames)
        if j >= s.look {
            let i = j - s.look;
            let y = s.w_out.iter().zip(&h).fold(0.0f32, |a, (w, x)| a + w * x) + s.b_out;
            if f0e[t + i] > 0.0 {
                f0e[i] += s.max_corr * libm::tanhf(y / s.max_corr * 10.0) / s.cents;
            }
        }
    }
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx")]
unsafe fn tune_avx(s: &TuneX, codes: &mut dyn FnMut(usize, &mut [u8]), f0e: &mut [f32], t: usize) {
    tune_body(s, codes, f0e, t)
}

// no fused multiply-adds: Rust doesn't contract a * b + c, so the same bits as tune_avx
#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,fma")]
unsafe fn tune_avx2(s: &TuneX, codes: &mut dyn FnMut(usize, &mut [u8]), f0e: &mut [f32], t: usize) {
    tune_body(s, codes, f0e, t)
}

#[allow(dead_code)]
unsafe fn tune_base(s: &TuneX, codes: &mut dyn FnMut(usize, &mut [u8]), f0e: &mut [f32], t: usize) {
    tune_body(s, codes, f0e, t)
}

fn pick() -> Option<Run> {
    #[cfg(target_arch = "x86_64")]
    match crate::kern::get().name {
        "avx" => return Some(tune_avx),
        "avx2+fma" | "avx512" => return Some(tune_avx2),
        _ => {}
    }
    // aarch64: NEON is the baseline, so the plain build of the loops vectorizes
    #[cfg(target_arch = "aarch64")]
    if crate::kern::get().name == "neon" {
        return Some(tune_base);
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A random TUNEG.BIN through pitch.rs and every version here: the same bits.
    #[test]
    fn matches_pitch() {
        let (ch, look, p) = (48usize, 3usize, 40usize);
        let mut s = 11u32;
        let mut rnd = |sc: f32| {
            s = s.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
            (s >> 8) as f32 / (1 << 24) as f32 * 2.0 * sc - sc
        };
        let mut b: Vec<u8> = Vec::new();
        for v in [0x474E5554u32, ch as u32, look as u32, p as u32] {
            b.extend(v.to_le_bytes());
        }
        for v in [0.5f32, 4.0, 3.0, 128.0] {
            b.extend(v.to_le_bytes());
        }
        let n = p + ch * (p + N_FEAT) + 3 * ch + 2 * (3 * ch * ch + 3 * ch) + ch + 1;
        for i in 0..n {
            b.extend(rnd(if i < p { 0.05 } else { 0.3 }).to_le_bytes());
        }
        let words: &'static mut [u32] = Box::leak(vec![0u32; b.len() / 4].into_boxed_slice());
        let bytes: &'static mut [u8] = unsafe { core::slice::from_raw_parts_mut(words.as_mut_ptr() as *mut u8, b.len()) };
        bytes.copy_from_slice(&b);
        let reference = crate::pitch::TuneG::parse(bytes);
        #[allow(unused_mut)] // only x86 adds versions
        let mut runs: Vec<(&str, Run)> = vec![("base", tune_base)];
        #[cfg(target_arch = "x86_64")]
        {
            if std::arch::is_x86_feature_detected!("avx") {
                runs.push(("avx", tune_avx));
            }
            if std::arch::is_x86_feature_detected!("avx2") && std::arch::is_x86_feature_detected!("fma") {
                runs.push(("avx2", tune_avx2));
            }
        }
        for t in [1usize, 2, 5, 40, 333] {
            let f0e: Vec<f32> = (0..3 * t).map(|i| if i >= t && i < 2 * t && i % 5 == 0 { -1.0 } else { 4.0 + rnd(0.5) }).collect();
            let code = |j: usize, out: &mut [u8]| {
                for (k, o) in out.iter_mut().enumerate() {
                    *o = ((j * 31 + k * 7) % 256) as u8;
                }
            };
            let mut want = f0e.clone();
            reference.tune(code, &mut want, t);
            assert!(want.iter().zip(&f0e).any(|(a, b)| a != b), "a degenerate test model");
            for (name, run) in &runs {
                let tx = TuneX::parse_with(bytes, *run);
                let mut got = f0e.clone();
                tx.tune(&mut |j, out| code(j, out), &mut got, t);
                for (i, (a, b)) in want.iter().zip(&got).enumerate() {
                    assert_eq!(a.to_bits(), b.to_bits(), "{name}: t {t} at {i}: {a} vs {b}");
                }
            }
        }
    }
}
