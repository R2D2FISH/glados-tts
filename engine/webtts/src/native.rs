//! The web target's own conv backend (glados-tts tools/k210/web_export.py, WNT2 files): F0Net and the decoder as
//! chains of 1-D time convs run directly over time in f32 (no KPU folding, halo or uint8 maps), f16 weights in the
//! file. Activations are time-major [T][C]; a dense layer accumulates 4 frames per pass over its weights, vectorized
//! over the output channels. On machines with whole-layer kernels (kern.rs, `Conv`) the dense weights are packed for
//! them at load and the layers run there instead.

fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}
fn f32_at(b: &[u8], o: usize) -> f32 {
    f32::from_le_bytes(b[o..o + 4].try_into().unwrap())
}
fn f16_to_f32(h: u16) -> f32 {
    let (s, e, m) = ((h >> 15) as u32, ((h >> 10) & 0x1f) as u32, (h & 0x3ff) as u32);
    let bits = if e == 0 {
        if m == 0 {
            s << 31
        } else {
            // subnormal: normalize
            let mut e2 = 127 - 15 + 1;
            let mut m2 = m;
            while m2 & 0x400 == 0 {
                m2 <<= 1;
                e2 -= 1;
            }
            (s << 31) | ((e2 as u32) << 23) | ((m2 & 0x3ff) << 13)
        }
    } else if e == 31 {
        (s << 31) | 0x7f80_0000 | (m << 13)
    } else {
        (s << 31) | ((e + 127 - 15) << 23) | (m << 13)
    };
    f32::from_bits(bits)
}

struct Layer {
    depthwise: bool,
    k: usize,
    ci: usize,
    co: usize,
    leaky: bool,
    fq: Option<(f32, f32)>,
    bias: Vec<f32>,
    w: Vec<f32>, // dense: [k][ci][co] (output channels innermost); depthwise: [k][co]
    conv: Option<crate::kern::Conv>, // this machine's whole-layer kernels: a dense w is then [k] kern::pack_dense blocks
}

pub struct Net {
    layers: Vec<Layer>,
    pub c_in: usize,
    pub c_out: usize,
    fq_in: Option<(Vec<f32>, Vec<f32>)>,
}

fn fake_quant(v: f32, lo: f32, hi: f32) -> f32 {
    let sc = 255.0 / (hi - lo).max(1e-6);
    libm::roundf((v - lo) * sc).clamp(0.0, 255.0) / sc + lo
}

impl Net {
    pub fn parse(b: &[u8]) -> Net {
        assert_eq!(&b[..4], b"WNT2", "WNT2 magic (tools/k210/web_export.py)");
        let (n, c_in, c_out, has_fq) = (u32_at(b, 4), u32_at(b, 8), u32_at(b, 12), u32_at(b, 16) != 0);
        let mut o = 20;
        let fs = |o: &mut usize, n: usize| -> Vec<f32> {
            let v = (0..n).map(|i| f32_at(b, *o + 4 * i)).collect();
            *o += 4 * n;
            v
        };
        let fq_in = if has_fq { Some((fs(&mut o, c_in), fs(&mut o, c_in))) } else { None };
        let mut layers = vec![];
        for _ in 0..n {
            let g = |i: usize| u32_at(b, o + 4 * i);
            let (dw, k, ci, co, act, q) = (g(0) != 0, g(1), g(2), g(3), g(4), g(5) != 0);
            let fq = q.then(|| (f32_at(b, o + 24), f32_at(b, o + 28)));
            o += 32;
            let bias = fs(&mut o, co);
            let ic = if dw { 1 } else { ci };
            let nw = co * ic * k;
            let raw: Vec<f32> = (0..nw).map(|i| f16_to_f32(u16::from_le_bytes([b[o + 2 * i], b[o + 2 * i + 1]]))).collect();
            o = (o + 2 * nw).div_ceil(4) * 4;
            // file [co][ic][k] -> dense [k][ci][co], depthwise [k][co]
            let mut w = vec![0.0f32; nw];
            for oc in 0..co {
                for i in 0..ic {
                    for j in 0..k {
                        let v = raw[(oc * ic + i) * k + j];
                        if dw {
                            w[j * co + oc] = v;
                        } else {
                            w[(j * ci + i) * co + oc] = v;
                        }
                    }
                }
            }
            let conv = crate::kern::get().conv;
            if conv.is_some() && !dw {
                w = w.chunks_exact(ci * co).flat_map(|tap| crate::kern::pack_dense(tap, ci, co)).collect();
            }
            layers.push(Layer { depthwise: dw, k, ci, co, leaky: act == 1, fq, bias, w, conv });
        }
        Net { layers, c_in, c_out, fq_in }
    }

    /// x: [t][c_in] -> [t][c_out]
    pub fn run(&self, x: &[f32], t: usize) -> Vec<f32> {
        assert_eq!(x.len(), t * self.c_in);
        let mut cur = x.to_vec();
        if let Some((lo, hi)) = &self.fq_in {
            for (i, v) in cur.iter_mut().enumerate() {
                let c = i % self.c_in;
                *v = fake_quant(*v, lo[c], hi[c]);
            }
        }
        for l in &self.layers {
            cur = l.run(&cur, t);
        }
        cur
    }
}

impl Layer {
    /// run's convolution on this machine's whole-layer kernels: y starts as the bias.
    fn run_conv(&self, conv: &crate::kern::Conv, x: &[f32], t: usize, y: &mut [f32]) {
        let (k, ci, co) = (self.k, self.ci, self.co);
        let p = k / 2;
        // the output frames whose tap j falls inside the input: f + j - p in 0..t
        let span = |j: usize| (p.saturating_sub(j).min(t), (t + p).saturating_sub(j).min(t));
        if !self.depthwise {
            let n = crate::kern::packed_len(ci, co);
            for j in 0..k {
                let (a, b) = span(j);
                if a < b {
                    conv.dense(&mut y[a * co..b * co], &x[(a + j - p) * ci..(b + j - p) * ci], &self.w[j * n..(j + 1) * n], ci, co);
                }
            }
            return;
        }
        let w = |j: usize| &self.w[j * co..(j + 1) * co];
        for (f, out) in y.chunks_exact_mut(co).enumerate() {
            let xr = |j: usize| &x[(f + j - p) * ci..(f + j - p + 1) * ci];
            if k == 3 && f >= 1 && f + 1 < t {
                conv.muladd3(out, [xr(0), xr(1), xr(2)], [w(0), w(1), w(2)]);
                continue;
            }
            for j in 0..k {
                let (a, b) = span(j);
                if (a..b).contains(&f) {
                    conv.muladd(out, xr(j), w(j));
                }
            }
        }
    }

    fn run(&self, x: &[f32], t: usize) -> Vec<f32> {
        let (k, ci, co) = (self.k, self.ci, self.co);
        let p = k / 2;
        let mut y = vec![0.0f32; t * co];
        for f in 0..t {
            y[f * co..(f + 1) * co].copy_from_slice(&self.bias);
        }
        if let Some(conv) = &self.conv {
            self.run_conv(conv, x, t, &mut y);
        } else if self.depthwise {
            for f in 0..t {
                let out = &mut y[f * co..(f + 1) * co];
                for j in 0..k {
                    let src = f as isize + j as isize - p as isize;
                    if src < 0 || src >= t as isize {
                        continue;
                    }
                    let xr = &x[src as usize * ci..(src as usize + 1) * ci];
                    let wr = &self.w[j * co..(j + 1) * co];
                    for ((o, &xv), &wv) in out.iter_mut().zip(xr).zip(wr) {
                        *o += xv * wv;
                    }
                }
            }
        } else {
            // 4 output frames per pass over the weights
            let mut f0 = 0;
            while f0 < t {
                let nf = 4.min(t - f0);
                let (y0, rest) = y[f0 * co..].split_at_mut(co);
                let (y1, rest) = if nf > 1 { rest.split_at_mut(co) } else { (&mut [][..], rest) };
                let (y2, rest) = if nf > 2 { rest.split_at_mut(co) } else { (&mut [][..], rest) };
                let y3 = if nf > 3 { &mut rest[..co] } else { &mut [][..] };
                for j in 0..k {
                    let xs: [Option<&[f32]>; 4] = core::array::from_fn(|q| {
                        let src = (f0 + q) as isize + j as isize - p as isize;
                        (q < nf && src >= 0 && src < t as isize).then(|| &x[src as usize * ci..(src as usize + 1) * ci])
                    });
                    for i in 0..ci {
                        let wr = &self.w[(j * ci + i) * co..(j * ci + i + 1) * co];
                        let a = [xs[0].map_or(0.0, |r| r[i]), xs[1].map_or(0.0, |r| r[i]), xs[2].map_or(0.0, |r| r[i]), xs[3].map_or(0.0, |r| r[i])];
                        if a == [0.0; 4] {
                            continue;
                        }
                        if nf == 4 {
                            // the common case, one pass over the weight row for all 4 frames (kern.rs: per machine)
                            crate::kern::axpy4(y0, y1, y2, y3, a, wr);
                            continue;
                        }
                        for (o, &wv) in y0.iter_mut().zip(wr) {
                            *o += a[0] * wv;
                        }
                        if nf > 1 {
                            for (o, &wv) in y1.iter_mut().zip(wr) {
                                *o += a[1] * wv;
                            }
                        }
                        if nf > 2 {
                            for (o, &wv) in y2.iter_mut().zip(wr) {
                                *o += a[2] * wv;
                            }
                        }
                        if nf > 3 {
                            for (o, &wv) in y3.iter_mut().zip(wr) {
                                *o += a[3] * wv;
                            }
                        }
                    }
                }
                f0 += 4;
            }
        }
        if let (Some(conv), true, None) = (&self.conv, self.leaky, self.fq) {
            conv.leaky(&mut y);
        } else if self.leaky || self.fq.is_some() {
            for v in y.iter_mut() {
                if self.leaky && *v < 0.0 {
                    *v *= 0.1;
                }
                if let Some((lo, hi)) = self.fq {
                    *v = fake_quant(*v, lo, hi);
                }
            }
        }
        y
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The whole-layer kernels against the portable loops, over the shapes where their edges are: partial tiles and
    /// vectors, every frame remainder, and lines shorter than the filter.
    #[test]
    fn conv_kernels_match_portable() {
        let Some(conv) = crate::kern::get().conv else { return };
        let mut s = 1u32;
        let mut rnd = |n: usize| -> Vec<f32> {
            let mut next = || {
                s = s.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
                (s >> 8) as f32 / (1 << 23) as f32 - 1.0
            };
            (0..n).map(|_| next()).collect()
        };
        for (depthwise, ci, co) in [(false, 5, 3), (false, 7, 16), (false, 3, 47), (false, 9, 48), (false, 4, 49), (false, 6, 81), (false, 2, 112), (true, 37, 37)] {
            for k in [1, 3, 5] {
                let w = rnd(k * co * if depthwise { 1 } else { ci });
                let packed = if depthwise { w.clone() } else { w.chunks_exact(ci * co).flat_map(|tap| crate::kern::pack_dense(tap, ci, co)).collect() };
                let layer = |w, conv| Layer { depthwise, k, ci, co, leaky: true, fq: None, bias: vec![0.1; co], w, conv };
                let (a, b) = (layer(w, None), layer(packed, Some(conv)));
                for t in 1..=19 {
                    let x = rnd(t * ci);
                    for (i, (p, q)) in a.run(&x, t).iter().zip(b.run(&x, t)).enumerate() {
                        assert!((p - q).abs() < 1e-5, "depthwise {depthwise} k {k} ci {ci} co {co} t {t} at {i}: {p} vs {q}");
                    }
                }
            }
        }
    }
}
