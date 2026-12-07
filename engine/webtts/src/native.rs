//! The web target's own conv backend (glados-tts tools/k210/web_export.py, WNT2 files): F0Net and the decoder as
//! chains of 1-D time convs run directly over time in f32 (no KPU folding, halo or uint8 maps), f16 weights in the
//! file. Activations are time-major [T][C]; a dense layer accumulates 4 frames per pass over its weights, vectorized
//! over the output channels.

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
            layers.push(Layer { depthwise: dw, k, ci, co, leaky: act == 1, fq, bias, w });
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
    fn run(&self, x: &[f32], t: usize) -> Vec<f32> {
        let (k, ci, co) = (self.k, self.ci, self.co);
        let p = k / 2;
        let mut y = vec![0.0f32; t * co];
        for f in 0..t {
            y[f * co..(f + 1) * co].copy_from_slice(&self.bias);
        }
        if self.depthwise {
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
        if self.leaky || self.fq.is_some() {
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
