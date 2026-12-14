//! The pitch path's CPU stages, shared by ttsrun (board) and pitchsim (QEMU accuracy check): decoder_f0e (F0Net's raw
//! contour -> the decoder's F0 input), TuneGRU (TUNEG.BIN), and the F0 channels of the decoder's input map. A port of
//! glados-tts tools/k210/pitch_ref.py, which keeps the device's f32 order of operations.
//!
//! TuneGRU is causal with its output `look` frames late, so it runs frame by frame with a few hundred bytes of state.
//! Its inputs are PhonemeNet's features, read as the decoder input map's u8 codes (the caller's `code(c, frame)`), and
//! the untuned contour's feats.

// torch.hann_window(9, periodic=False)[1:-1] normalized, and sigmoid(+-4), as numpy computes them in f32
const HANN7: [u32; 7] = [0x3d15f61a, 0x3e000000, 0x3e5a827a, 0x3e800000, 0x3e5a827a, 0x3e000000, 0x3d15f61a];
const SIG_P4: u32 = 0x3f7b6541;
const SIG_M4: u32 = 0x3c9357d1;

/// [3][T] F0Net output (log F0, voicing logit, energy) -> [3][T] decoder F0 input (pitch_ref.decoder_f0e).
pub fn decoder_f0e(raw: &[f32], t: usize, cents: f32, vthr: f32, out: &mut [f32]) {
    let (r0, r1, r2) = (&raw[..t], &raw[t..2 * t], &raw[2 * t..3 * t]);
    let (lf0, rest) = out[..3 * t].split_at_mut(t);
    let (lv, le) = rest.split_at_mut(t);
    // log F0 linear across unvoiced gaps (np.interp in f64: edges hold the nearest voiced value), + the cents offset
    let shift = (cents as f64 * core::f64::consts::LN_2 / 1200.0) as f32;
    let mut prev: Option<usize> = None;
    let mut next = (0..t).find(|&i| r1[i] > vthr);
    for i in 0..t {
        if next == Some(i) {
            prev = next;
            next = (i + 1..t).find(|&j| r1[j] > vthr);
        }
        let v = match (prev, next) {
            (None, None) => r0[i] as f64,
            (Some(a), None) => r0[a] as f64,
            (None, Some(b)) => r0[b] as f64,
            (Some(a), Some(b)) => {
                if a == i {
                    r0[a] as f64
                } else {
                    let slope = (r0[b] as f64 - r0[a] as f64) / (b - a) as f64;
                    slope * (i - a) as f64 + r0[a] as f64
                }
            }
        };
        le[i] = v as f32 + shift; // scratch: lf before smoothing
    }
    // 7-tap Hann smoothing, edge padded, summed in tap order
    for i in 0..t {
        let mut s = 0.0f32;
        for (k, h) in HANN7.iter().enumerate() {
            let j = (i + k).saturating_sub(3).min(t - 1);
            s += f32::from_bits(*h) * le[j];
        }
        lf0[i] = s;
    }
    // voicing: the hard +-4 logit through a sigmoid, 5-frame mean (edge padded), back to a logit
    let p = |j: usize| f32::from_bits(if r1[j] > vthr { SIG_P4 } else { SIG_M4 });
    for i in 0..t {
        let mut s = 0.0f32;
        for k in 0..5 {
            s += p((i + k).saturating_sub(2).min(t - 1));
        }
        let pm = (s / 5.0).clamp(1e-4, 0.9999);
        lv[i] = libm::logf(pm / (1.0 - pm));
    }
    le.copy_from_slice(r2);
}

/// One decoder-input F0 value -> its u8 code: the map is fold_time(x) * in_scale, quantized as kpu.QParam.q (f64,
/// round half to even).
pub fn quant_in(v: f32, in_scale: f32, iq_scale: f32, iq_zp: u32) -> u8 {
    libm::rint(v as f64 * in_scale as f64 * iq_scale as f64 + iq_zp as f64).clamp(0.0, 255.0) as u8
}

// ---- int8-weight matvec, hand-scheduled asm (the head projection) ----
/// acc += W[2 rows] . x over n inputs, 8 frames at once. Per input: the 2 weight bytes and the 8 frame values load first
/// (r0 / r1 advance `ws` bytes, x `xs` bytes), then 2 int -> float converts and 16 fmadd.s, so nothing waits on its load
/// (the f32 dot2x8 this replaces: 1.9 cycles/MAC; the compiled loop stalled at 6.3). The caller applies the row scales.
#[cfg(target_arch = "riscv64")]
#[inline(always)]
pub fn dot2x8_i8(px: *const f32, xs: usize, r0: *const i8, r1: *const i8, ws: usize, n: usize, a: &mut [f32; 8], b: &mut [f32; 8]) {
    let ([mut a0, mut a1, mut a2, mut a3, mut a4, mut a5, mut a6, mut a7], [mut b0, mut b1, mut b2, mut b3, mut b4, mut b5, mut b6, mut b7]) = (*a, *b);
    unsafe {
        core::arch::asm!(
            "2:",
            "lb {t0}, 0({p0})", "lb {t1}, 0({p1})",
            "flw {x0}, 0({px})", "flw {x1}, 4({px})", "flw {x2}, 8({px})", "flw {x3}, 12({px})",
            "flw {x4}, 16({px})", "flw {x5}, 20({px})", "flw {x6}, 24({px})", "flw {x7}, 28({px})",
            "add {p0}, {p0}, {ws}", "add {p1}, {p1}, {ws}", "add {px}, {px}, {xs}",
            "fcvt.s.w {w0}, {t0}", "fcvt.s.w {w1}, {t1}",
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
            t0 = out(reg) _, t1 = out(reg) _,
            p0 = inout(reg) r0 => _, p1 = inout(reg) r1 => _, px = inout(reg) px => _, n = inout(reg) n => _,
            xs = in(reg) xs, ws = in(reg) ws,
            options(nostack, readonly),
        );
    }
    *a = [a0, a1, a2, a3, a4, a5, a6, a7];
    *b = [b0, b1, b2, b3, b4, b5, b6, b7];
}

/// The same off the board (webtts: the browser build): plain multiply-adds, not fused, so the last bits can differ.
#[cfg(not(target_arch = "riscv64"))]
#[inline(always)]
pub fn dot2x8_i8(px: *const f32, xs: usize, r0: *const i8, r1: *const i8, ws: usize, n: usize, a: &mut [f32; 8], b: &mut [f32; 8]) {
    for i in 0..n {
        let (w0, w1) = unsafe { (*r0.add(i * ws) as f32, *r1.add(i * ws) as f32) };
        let x = unsafe { core::slice::from_raw_parts((px as *const u8).add(i * xs) as *const f32, 8) };
        for f in 0..8 {
            a[f] += w0 * x[f];
            b[f] += w1 * x[f];
        }
    }
}

// ---- TuneGRU ----
// webtts on x86 and aarch64 runs a copy laid out for vectors, engine/webtts/src/tunex.rs: a change to TuneG's
// arithmetic here has to be made there too (its test and glados-bench --golden catch a difference).
const MAX_CH: usize = 64;
const MAX_P: usize = 256;
const N_FEAT: usize = 6;

pub struct TuneG {
    ch: usize,
    look: usize,
    p: usize, // PhonemeNet channels (the map's first p)
    max_corr: f32,
    a440: f32,
    cents: f32,
    zp: f32,
    dq: &'static [f32],    // [p] code -> feature: (code - zp) * dq
    w_in: &'static [f32],  // [ch][p + N_FEAT]
    b_in: &'static [f32],  // [ch]
    ln_w: &'static [f32],  // [ch]
    ln_b: &'static [f32],  // [ch]
    w_ih: &'static [f32],  // [3 ch][ch], gates r, z, n
    b_ih: &'static [f32],  // [3 ch]
    w_hh: &'static [f32],  // [3 ch][ch]
    b_hh: &'static [f32],  // [3 ch]
    w_out: &'static [f32], // [ch]
    b_out: f32,
}

fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}
fn f32s(b: &'static [u8], off: usize, n: usize) -> &'static [f32] {
    assert!((b.as_ptr() as usize + off) % 4 == 0 && off + 4 * n <= b.len());
    unsafe { core::slice::from_raw_parts(b.as_ptr().add(off) as *const f32, n) }
}
#[inline(always)]
fn dot(w: &[f32], x: &[f32]) -> f32 {
    w.iter().zip(x).fold(0.0, |a, (w, x)| a + w * x)
}
#[inline(always)]
fn sigmoid(a: f32) -> f32 {
    1.0 / (1.0 + libm::expf(-a))
}

impl TuneG {
    /// TUNEG.BIN (pitch_ref.write_tune), 4-byte aligned.
    pub fn parse(b: &'static [u8]) -> TuneG {
        assert_eq!(u32_at(b, 0), 0x474E5554, "TUNG magic");
        let (ch, look, p) = (u32_at(b, 4), u32_at(b, 8), u32_at(b, 12));
        assert!(ch <= MAX_CH && p <= MAX_P, "TuneGRU built for ch <= {MAX_CH}, p <= {MAX_P}");
        let k = f32s(b, 16, 4);
        let mut o = 32;
        let mut take = |n: usize| {
            let v = f32s(b, o, n);
            o += 4 * n;
            v
        };
        let (dq, w_in, b_in, ln_w, ln_b) = (take(p), take(ch * (p + N_FEAT)), take(ch), take(ch), take(ch));
        let (w_ih, b_ih, w_hh, b_hh, w_out, b_out) = (take(3 * ch * ch), take(3 * ch), take(3 * ch * ch), take(3 * ch), take(ch), take(1)[0]);
        assert_eq!(o, b.len(), "TUNEG size");
        TuneG { ch, look, p, max_corr: k[0], a440: k[1], cents: k[2], zp: k[3], dq, w_in, b_in, ln_w, ln_b, w_ih, b_ih, w_hh, b_hh, w_out, b_out }
    }

    /// TuneGRU's correction applied to f0e ([3][T], from decoder_f0e) in place: voiced frames' log F0 += cents / CENTS.
    /// `codes(i, out)`: frame i's PhonemeNet channels 0..out.len(), as the decoder input map's u8 codes (one call per
    /// frame, so ttsrun takes its AI SRAM lock once per frame).
    pub fn tune(&self, mut codes: impl FnMut(usize, &mut [u8]), f0e: &mut [f32], t: usize) {
        let (ch, p, ni) = (self.ch, self.p, self.p + N_FEAT);
        let (mut u, mut x, mut h) = ([0.0f32; MAX_P + N_FEAT], [0.0f32; MAX_CH], [0.0f32; MAX_CH]);
        let (mut gi, mut gh) = ([0.0f32; 3 * MAX_CH], [0.0f32; 3 * MAX_CH]);
        let mut q = [0u8; MAX_P];
        let mut prev = 0.0f32; // the frame before's (untuned) cents
        for j in 0..t + self.look {
            // input projection (zero past the line's end: the lookahead's padding)
            if j < t {
                let v = f0e[t + j] > 0.0;
                let c = if v { (f0e[j] - self.a440) * self.cents } else { 0.0 };
                let ph = 2.0 * core::f32::consts::PI * c / 100.0;
                let d = if j == 0 { 0.0 } else { (c - prev).clamp(-200.0, 200.0) / 100.0 };
                prev = c;
                codes(j, &mut q[..p]);
                for (k, uk) in u[..p].iter_mut().enumerate() {
                    *uk = (q[k] as f32 - self.zp) * self.dq[k];
                }
                u[p..ni].copy_from_slice(&[c / 1200.0, libm::sinf(ph), libm::cosf(ph), if v { 1.0 } else { 0.0 }, f0e[2 * t + j], d]);
                for o in 0..ch {
                    x[o] = dot(&self.w_in[o * ni..(o + 1) * ni], &u[..ni]) + self.b_in[o];
                }
            } else {
                x[..ch].fill(0.0);
            }
            // LayerNorm
            let mu = x[..ch].iter().sum::<f32>() / ch as f32;
            let var = x[..ch].iter().map(|v| (v - mu) * (v - mu)).sum::<f32>() / ch as f32;
            let sd = libm::sqrtf(var + 1e-5);
            for o in 0..ch {
                x[o] = (x[o] - mu) / sd * self.ln_w[o] + self.ln_b[o];
            }
            // GRU step
            for g in 0..3 * ch {
                gi[g] = dot(&self.w_ih[g * ch..(g + 1) * ch], &x[..ch]) + self.b_ih[g];
                gh[g] = dot(&self.w_hh[g * ch..(g + 1) * ch], &h[..ch]) + self.b_hh[g];
            }
            for o in 0..ch {
                let r = sigmoid(gi[o] + gh[o]);
                let z = sigmoid(gi[ch + o] + gh[ch + o]);
                let n = libm::tanhf(gi[2 * ch + o] + r * gh[2 * ch + o]);
                h[o] = (1.0 - z) * n + z * h[o];
            }
            // output for frame j - look: bounded cents -> log F0 (voiced frames)
            if j >= self.look {
                let i = j - self.look;
                let y = dot(self.w_out, &h[..ch]) + self.b_out;
                if f0e[t + i] > 0.0 {
                    f0e[i] += self.max_corr * libm::tanhf(y / self.max_corr * 10.0) / self.cents;
                }
            }
        }
    }
}
