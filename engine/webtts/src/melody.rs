//! The word melody model (glados-tts prosody_lm, arch hybrid; full_student.Melody), f32: one pass over the sentence's
//! segments (words and separators) -> a 50-cent level code per word, which the level-conditioned F0Net reads as 3
//! frame channels. MELO.BIN from tools/k210/web_export.py --lm. Blocks: RWKV-4 (token shift, WKV recurrence in the
//! numerically stable form, squared-ReLU channel mix) and bidirectional multi-head attention (GELU FFN), alternating.

/// Word levels are sampled, not argmaxed (blind A/B 2026-11-11: every best pick went to a sampled take; greedy
/// narrowed her melody to ~half of the teacher's distance from her). 0.9 sits between the two clean temperatures.
pub const MELODY_TEMP: f32 = 0.9;

/// A small deterministic generator seeded from the line's tokens, so a line always reads the same way
/// (FNV-1a over the tokens, then splitmix64 steps).
pub struct LineRng(u64);

impl LineRng {
    pub fn from_tokens<I: IntoIterator<Item = u32>>(tok: I) -> LineRng {
        let mut h = 0xcbf2_9ce4_8422_2325u64;
        for t in tok {
            for b in t.to_le_bytes() {
                h = (h ^ b as u64).wrapping_mul(0x0100_0000_01b3);
            }
        }
        LineRng(h)
    }

    /// uniform in [0, 1)
    pub fn next_f32(&mut self) -> f32 {
        self.0 = self.0.wrapping_add(0x9e37_79b9_7f4a_7c15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
        ((z ^ (z >> 31)) >> 40) as f32 / (1u64 << 24) as f32
    }
}

/// One code from a row of logits: the top one at temp <= 0, else a draw from softmax(logits / temp).
pub fn pick(lo: &[f32], temp: f32, rng: &mut LineRng) -> usize {
    let top = lo.iter().enumerate().fold((0, f32::NEG_INFINITY), |b, (i, &v)| if v > b.1 { (i, v) } else { b });
    if temp <= 0.0 {
        return top.0;
    }
    let z: f32 = lo.iter().map(|&v| libm::expf((v - top.1) / temp)).sum();
    let mut u = rng.next_f32() * z;
    for (i, &v) in lo.iter().enumerate() {
        u -= libm::expf((v - top.1) / temp);
        if u < 0.0 {
            return i;
        }
    }
    top.0
}

fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}

struct Rd<'a> {
    b: &'a [u8],
    o: usize,
}
impl Rd<'_> {
    fn u(&mut self) -> usize {
        let v = u32_at(self.b, self.o);
        self.o += 4;
        v
    }
    fn f(&mut self, n: usize) -> Vec<f32> {
        let v = (0..n).map(|i| f32::from_le_bytes(self.b[self.o + 4 * i..self.o + 4 * i + 4].try_into().unwrap())).collect();
        self.o += 4 * n;
        v
    }
    /// a [n_out][n_in] matrix, stored transposed ([n_in][n_out]) for lin
    fn m(&mut self, n_out: usize, n_in: usize) -> Vec<f32> {
        let w = self.f(n_out * n_in);
        (0..n_in * n_out).map(|i| w[(i % n_out) * n_in + i / n_out]).collect()
    }
}

enum Blk {
    Rwkv { ln1: (Vec<f32>, Vec<f32>), ln2: (Vec<f32>, Vec<f32>), mk: Vec<f32>, mv: Vec<f32>, mr: Vec<f32>, decay: Vec<f32>, first: Vec<f32>,
           k: Vec<f32>, v: Vec<f32>, r: Vec<f32>, o: Vec<f32>, fmk: Vec<f32>, fmr: Vec<f32>, fk: Vec<f32>, fv: Vec<f32>, fr: Vec<f32> },
    Attn { ln1: (Vec<f32>, Vec<f32>), ln2: (Vec<f32>, Vec<f32>), in_w: Vec<f32>, in_b: Vec<f32>, out_w: Vec<f32>, out_b: Vec<f32>,
           f0w: Vec<f32>, f0b: Vec<f32>, f2w: Vec<f32>, f2b: Vec<f32> },
}

pub struct Melody {
    pub in_dim: usize,
    d: usize,
    hidden: usize,
    pub n_codes: usize,
    heads: usize,
    pub first: usize,
    pub bin: f32,
    pub range: f32,
    pub gain: f32,
    presets: Vec<(usize, Vec<f32>)>,
    inp_w: Vec<f32>,
    inp_b: Vec<f32>,
    ln0: (Vec<f32>, Vec<f32>),
    blocks: Vec<Blk>,
    ln_out: (Vec<f32>, Vec<f32>),
    head_w: Vec<f32>,
    head_b: Vec<f32>,
}

/// y [n_out] = W x + b, W stored transposed ([n_in][n_out], Rd::m). Each output adds its terms in input order, as a
/// dot product over W's row would; the loop runs over the outputs so that it vectorizes.
fn lin(wt: &[f32], b: Option<&[f32]>, x: &[f32], n_out: usize) -> Vec<f32> {
    let mut y = b.map_or_else(|| vec![0.0f32; n_out], |b| b[..n_out].to_vec());
    for (row, &xk) in wt.chunks_exact(n_out).zip(x) {
        for (y, &w) in y.iter_mut().zip(row) {
            *y += w * xk;
        }
    }
    y
}

fn ln(x: &[f32], p: &(Vec<f32>, Vec<f32>)) -> Vec<f32> {
    let n = x.len() as f32;
    let mu = x.iter().sum::<f32>() / n;
    let var = x.iter().map(|v| (v - mu) * (v - mu)).sum::<f32>() / n;
    let sd = (var + 1e-5).sqrt();
    x.iter().enumerate().map(|(i, v)| (v - mu) / sd * p.0[i] + p.1[i]).collect()
}

fn sigmoid(a: f32) -> f32 {
    1.0 / (1.0 + libm::expf(-a))
}

fn gelu(a: f32) -> f32 {
    0.5 * a * (1.0 + libm::erff(a / core::f32::consts::SQRT_2))
}

impl Melody {
    pub fn parse(b: &[u8]) -> Melody {
        assert_eq!(&b[..4], b"MEL1", "MEL1 magic (tools/k210/web_export.py --lm)");
        let mut r = Rd { b, o: 4 };
        let (in_dim, d, hidden, n_codes, heads, nb, first) = (r.u(), r.u(), r.u(), r.u(), r.u(), r.u(), r.u());
        let g = r.f(3);
        let np = r.u();
        let presets = (0..np).map(|_| (r.u(), r.f(16))).collect();
        let (inp_w, inp_b) = (r.m(d, in_dim), r.f(d));
        let ln0 = (r.f(d), r.f(d));
        let mut blocks = vec![];
        for _ in 0..nb {
            blocks.push(if r.u() == 1 {
                Blk::Attn { ln1: (r.f(d), r.f(d)), ln2: (r.f(d), r.f(d)), in_w: r.m(3 * d, d), in_b: r.f(3 * d), out_w: r.m(d, d), out_b: r.f(d),
                            f0w: r.m(hidden, d), f0b: r.f(hidden), f2w: r.m(d, hidden), f2b: r.f(d) }
            } else {
                Blk::Rwkv { ln1: (r.f(d), r.f(d)), ln2: (r.f(d), r.f(d)), mk: r.f(d), mv: r.f(d), mr: r.f(d), decay: r.f(d), first: r.f(d),
                            k: r.m(d, d), v: r.m(d, d), r: r.m(d, d), o: r.m(d, d), fmk: r.f(d), fmr: r.f(d),
                            fk: r.m(hidden, d), fv: r.m(d, hidden), fr: r.m(d, d) }
            });
        }
        let ln_out = (r.f(d), r.f(d));
        let (head_w, head_b) = (r.m(n_codes, d), r.f(n_codes));
        assert_eq!(r.o, b.len(), "MELO size");
        Melody { in_dim, d, hidden, n_codes, heads, first, bin: g[0], range: g[1], gain: g[2], presets, inp_w, inp_b, ln0, blocks, ln_out, head_w, head_b }
    }

    /// the preset's frame style (StyleProj's 16 frame channels), the rows' second part
    pub fn s_frame(&self, cl: usize) -> Option<&[f32]> {
        self.presets.iter().find(|p| p.0 == cl).map(|p| &p.1[..])
    }

    /// rows [S][in_dim] -> logits [S][n_codes]
    pub fn logits(&self, rows: &[f32]) -> Vec<f32> {
        let (d, hid) = (self.d, self.hidden);
        let s = rows.len() / self.in_dim;
        let mut x: Vec<Vec<f32>> = (0..s).map(|t| ln(&lin(&self.inp_w, Some(&self.inp_b), &rows[t * self.in_dim..(t + 1) * self.in_dim], d), &self.ln0)).collect();
        for blk in &self.blocks {
            match blk {
                Blk::Rwkv { ln1, ln2, mk, mv, mr, decay, first, k, v, r, o, fmk, fmr, fk, fv, fr } => {
                    let h: Vec<Vec<f32>> = x.iter().map(|xt| ln(xt, ln1)).collect();
                    let mix = |t: usize, m: &[f32]| -> Vec<f32> {
                        (0..d).map(|i| h[t][i] * m[i] + if t > 0 { h[t - 1][i] } else { 0.0 } * (1.0 - m[i])).collect()
                    };
                    let (mut aa, mut bb, mut pp) = (vec![0.0f32; d], vec![0.0f32; d], vec![-1e30f32; d]);
                    for t in 0..s {
                        let kt = lin(k, None, &mix(t, mk), d);
                        let vt = lin(v, None, &mix(t, mv), d);
                        let rt: Vec<f32> = lin(r, None, &mix(t, mr), d).into_iter().map(sigmoid).collect();
                        let mut wkv = vec![0.0f32; d];
                        for i in 0..d {
                            let ww = first[i] + kt[i];
                            let p = pp[i].max(ww);
                            let (e1, e2) = (libm::expf(pp[i] - p), libm::expf(ww - p));
                            wkv[i] = (e1 * aa[i] + e2 * vt[i]) / (e1 * bb[i] + e2);
                            let ww = pp[i] - libm::expf(decay[i]);
                            let p = ww.max(kt[i]);
                            let (e1, e2) = (libm::expf(ww - p), libm::expf(kt[i] - p));
                            aa[i] = e1 * aa[i] + e2 * vt[i];
                            bb[i] = e1 * bb[i] + e2;
                            pp[i] = p;
                        }
                        let rw: Vec<f32> = (0..d).map(|i| rt[i] * wkv[i]).collect();
                        let out = lin(o, None, &rw, d);
                        for i in 0..d {
                            x[t][i] += out[i];
                        }
                    }
                    let h2: Vec<Vec<f32>> = x.iter().map(|xt| ln(xt, ln2)).collect();
                    for t in 0..s {
                        let m = |mm: &[f32]| -> Vec<f32> {
                            (0..d).map(|i| h2[t][i] * mm[i] + if t > 0 { h2[t - 1][i] } else { 0.0 } * (1.0 - mm[i])).collect()
                        };
                        let kk: Vec<f32> = lin(fk, None, &m(fmk), hid).into_iter().map(|a| { let a = a.max(0.0); a * a }).collect();
                        let vv = lin(fv, None, &kk, d);
                        let rr = lin(fr, None, &m(fmr), d);
                        for i in 0..d {
                            x[t][i] += sigmoid(rr[i]) * vv[i];
                        }
                    }
                }
                Blk::Attn { ln1, ln2, in_w, in_b, out_w, out_b, f0w, f0b, f2w, f2b } => {
                    let qkv: Vec<Vec<f32>> = x.iter().map(|xt| lin(in_w, Some(in_b), &ln(xt, ln1), 3 * d)).collect();
                    let dh = d / self.heads;
                    let sc = 1.0 / (dh as f32).sqrt();
                    let mut att = vec![vec![0.0f32; d]; s];
                    for hd in 0..self.heads {
                        let o = hd * dh;
                        for i in 0..s {
                            let sco: Vec<f32> = (0..s).map(|j| (0..dh).map(|e| qkv[i][o + e] * qkv[j][d + o + e]).sum::<f32>() * sc).collect();
                            let mx = sco.iter().cloned().fold(f32::NEG_INFINITY, f32::max);
                            let ex: Vec<f32> = sco.iter().map(|v| libm::expf(v - mx)).collect();
                            let z: f32 = ex.iter().sum();
                            for e in 0..dh {
                                att[i][o + e] = (0..s).map(|j| ex[j] / z * qkv[j][2 * d + o + e]).sum();
                            }
                        }
                    }
                    for t in 0..s {
                        let out = lin(out_w, Some(out_b), &att[t], d);
                        for i in 0..d {
                            x[t][i] += out[i];
                        }
                        let h2 = ln(&x[t], ln2);
                        let f: Vec<f32> = lin(f0w, Some(f0b), &h2, hid).into_iter().map(gelu).collect();
                        let out = lin(f2w, Some(f2b), &f, d);
                        for i in 0..d {
                            x[t][i] += out[i];
                        }
                    }
                }
            }
        }
        x.iter().flat_map(|xt| lin(&self.head_w, Some(&self.head_b), &ln(xt, &self.ln_out), self.n_codes)).collect()
    }

    /// greedy codes per segment
    pub fn codes(&self, rows: &[f32]) -> Vec<usize> {
        let mut rng = LineRng(0);
        self.logits(rows).chunks(self.n_codes).map(|r| pick(r, 0.0, &mut rng)).collect()
    }

    /// codes per segment sampled at `temp` (greedy at 0), separators included (their codes are ignored)
    pub fn codes_sampled(&self, rows: &[f32], temp: f32, rng: &mut LineRng) -> Vec<usize> {
        self.logits(rows).chunks(self.n_codes).map(|r| pick(r, temp, rng)).collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pick_matches_softmax_and_is_deterministic() {
        let lo = [1.0f32, 0.2, -0.5, 2.0, 0.0];
        for &t in &[0.5f32, 0.9, 1.5] {
            let mx = 2.0f32;
            let e: Vec<f32> = lo.iter().map(|v| ((v - mx) / t).exp()).collect();
            let z: f32 = e.iter().sum();
            let mut rng = LineRng::from_tokens([7u32, 42, 3]);
            let n = 200_000;
            let mut c = [0usize; 5];
            for _ in 0..n {
                c[pick(&lo, t, &mut rng)] += 1;
            }
            for i in 0..5 {
                let (f, p) = (c[i] as f32 / n as f32, e[i] / z);
                assert!((f - p).abs() < 0.006, "T {t} code {i}: {f} vs {p}");
            }
        }
        let draw = |seed: [u32; 3]| { let mut r = LineRng::from_tokens(seed); (0..20).map(|_| pick(&lo, 0.9, &mut r)).collect::<Vec<_>>() };
        assert_eq!(draw([1, 2, 3]), draw([1, 2, 3]));
        assert_ne!(draw([1, 2, 3]), draw([1, 2, 4]));
        assert_eq!(pick(&lo, 0.0, &mut LineRng::from_tokens([1u32])), 3);
    }
}
