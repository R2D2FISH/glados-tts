//! The word melody model on the board (glados-tts prosody_lm, arch hybrid; webtts/src/melody.rs in f32): one pass over a
//! piece's segments (words and separators) -> a 50-cent level code per word, which the level-conditioned F0Net reads as 3
//! frame channels. MELQ.BIN (tools/k210/web_export.py write_melody_q) lives in the AI SRAM above the KPU's maps, 1 MB in:
//! main SRAM has no room for its 640 KB. Matrices are f16; each row is fetched under `ai()` (hart 0 is rendering), then
//! converted and used outside the lock.

use crate::ai;
use k210::kpu;

/// Word levels are sampled, not argmaxed (blind A/B 2026-11-11), seeded from the piece's tokens; same generator and
/// draw as webtts/src/melody.rs (LineRng, pick), so the board and the web reader read a line alike.
pub const MELODY_TEMP: f32 = 0.9;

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

pub const AI_LINE: usize = 16384; // 1 MB in; the decoder's maps end at line 13824
pub const MAX_BYTES: usize = 768 << 10;
const D: usize = 128;
const HID: usize = 256;
const MAX_COLS: usize = 216; // in_dim 210, padded
pub const MAX_SEG: usize = 60; // the longest of 400 test lines has 55

static mut X: [[f32; D]; MAX_SEG] = [[0.0; D]; MAX_SEG];
static mut H: [[f32; 2 * D]; MAX_SEG] = [[0.0; 2 * D]; MAX_SEG]; // RWKV: ln1 / ln2 of x; attention: k, v

#[derive(Clone, Copy, Default)]
struct Mat {
    off: usize,
    stride: usize,
    cols: usize,
}

#[derive(Clone, Copy, Default)]
struct Blk {
    attn: bool,
    ln1w: usize,
    ln1b: usize,
    ln2w: usize,
    ln2b: usize,
    // RWKV
    mk: usize,
    mv: usize,
    mr: usize,
    decay: usize,
    first: usize,
    k: Mat,
    v: Mat,
    r: Mat,
    o: Mat,
    fmk: usize,
    fmr: usize,
    fk: Mat,
    fv: Mat,
    fr: Mat,
    // attention (in_w in `k`, out in `o`, FFN in `fk`, `fv`)
    in_b: usize,
    out_b: usize,
    f0b: usize,
    f2b: usize,
}

pub struct Melody {
    pub first: usize,
    pub bin: f32,
    pub range: f32,
    pub gain: f32,
    heads: usize,
    n_codes: usize,
    presets: [(u32, usize); 8],
    np: usize,
    inp: Mat,
    inp_b: usize,
    ln0w: usize,
    ln0b: usize,
    blocks: [Blk; 4],
    nb: usize,
    lnow: usize,
    lnob: usize,
    head: Mat,
    head_b: usize,
}

#[inline(always)]
fn base() -> *mut u8 {
    kpu::line_ptr(AI_LINE)
}

#[inline(always)]
fn f16_to_f32(h: u16) -> f32 {
    let (s, e, m) = ((h as u32 & 0x8000) << 16, (h as u32 >> 10) & 31, h as u32 & 0x3ff);
    if e == 0 {
        let v = m as f32 * f32::from_bits(0x3380_0000); // 2^-24
        if s != 0 { -v } else { v }
    } else {
        f32::from_bits(s | (e + 112) << 23 | m << 13)
    }
}

fn u32_at(off: usize) -> u32 {
    unsafe { (base().add(off) as *const u32).read_volatile() }
}

/// An f32 vector of the file
fn vec_into(off: usize, out: &mut [f32]) {
    ai(|| {
        for (i, v) in out.iter_mut().enumerate() {
            *v = f32::from_bits(u32_at(off + 4 * i));
        }
    });
}

/// y [rows] = (M [rows][cols] x) (+ b): a row at a time, the lock only for its fetch
#[inline(never)]
fn lin(m: &Mat, row0: usize, b: Option<usize>, x: &[f32], y: &mut [f32]) {
    let mut raw = [0u64; HID / 4]; // the widest rows
    let mut w = [0.0f32; 256];
    let n8 = m.stride / 8;
    let mut bias = [0.0f32; 3 * D];
    if let Some(off) = b {
        vec_into(off + 4 * row0, &mut bias[..y.len()]);
    }
    for (o, yo) in y.iter_mut().enumerate() {
        let p = unsafe { base().add(m.off + (row0 + o) * m.stride) } as *const u64;
        ai(|| {
            for (i, r) in raw[..n8].iter_mut().enumerate() {
                *r = unsafe { p.add(i).read_volatile() };
            }
        });
        for c in 0..m.cols {
            w[c] = f16_to_f32((raw[c / 4] >> (16 * (c % 4))) as u16);
        }
        *yo = w[..m.cols].iter().zip(x).fold(bias[o], |a, (w, x)| a + w * x);
    }
}

/// LayerNorm
#[inline(never)]
fn ln(x: &[f32; D], wo: usize, bo: usize, out: &mut [f32]) {
    let (mut w, mut b) = ([0.0f32; D], [0.0f32; D]);
    vec_into(wo, &mut w);
    vec_into(bo, &mut b);
    let mu = x.iter().sum::<f32>() / D as f32;
    let var = x.iter().map(|v| (v - mu) * (v - mu)).sum::<f32>() / D as f32;
    let sd = libm::sqrtf(var + 1e-5);
    for i in 0..D {
        out[i] = (x[i] - mu) / sd * w[i] + b[i];
    }
}

fn sigmoid(a: f32) -> f32 {
    1.0 / (1.0 + libm::expf(-a))
}

fn gelu(a: f32) -> f32 {
    0.5 * a * (1.0 + libm::erff(a / core::f32::consts::SQRT_2))
}

impl Melody {
    /// MELQ.BIN, already in the AI SRAM (hart 1 idle)
    pub fn parse() -> Melody {
        let mut o = 0usize;
        let mut u = || {
            let v = u32_at(o) as usize;
            o += 4;
            v
        };
        assert_eq!(u(), 0x514C_454D, "MELQ magic");
        let (in_dim, d, hidden, n_codes, heads, nb, first) = (u(), u(), u(), u(), u(), u(), u());
        assert!(d == D && hidden == HID && in_dim + 6 == MAX_COLS && nb <= 4, "melody built for d {D}, hidden {HID}, in 210");
        assert!(n_codes <= 64 && first < n_codes, "melody: {n_codes} codes (run's logit buffer holds 64; codes are stored as u8)");
        let g = [f32::from_bits(u() as u32), f32::from_bits(u() as u32), f32::from_bits(u() as u32)];
        let np = u();
        assert!(np <= 8);
        let al = |o: &mut usize| *o = (*o + 7) & !7;
        al(&mut o);
        let mut m = Melody { first, bin: g[0], range: g[1], gain: g[2], heads, n_codes, presets: [(0, 0); 8], np, inp: Mat::default(), inp_b: 0,
                             ln0w: 0, ln0b: 0, blocks: [Blk::default(); 4], nb, lnow: 0, lnob: 0, head: Mat::default(), head_b: 0 };
        let v = |o: &mut usize, n: usize| {
            let a = *o;
            *o = (a + 4 * n + 7) & !7;
            a
        };
        let t = |o: &mut usize, rows: usize, cols: usize| {
            let stride = (cols * 2 + 7) & !7;
            let r = Mat { off: *o, stride, cols };
            *o += rows * stride;
            r
        };
        for p in 0..np {
            let c = u32_at(o);
            o += 8;
            m.presets[p] = (c, o);
            v(&mut o, 16);
        }
        m.inp = t(&mut o, D, in_dim);
        m.inp_b = v(&mut o, D);
        m.ln0w = v(&mut o, D);
        m.ln0b = v(&mut o, D);
        for b in m.blocks[..nb].iter_mut() {
            b.attn = u32_at(o) != 0;
            o += 8;
            b.ln1w = v(&mut o, D);
            b.ln1b = v(&mut o, D);
            b.ln2w = v(&mut o, D);
            b.ln2b = v(&mut o, D);
            if b.attn {
                b.k = t(&mut o, 3 * D, D);
                b.in_b = v(&mut o, 3 * D);
                b.o = t(&mut o, D, D);
                b.out_b = v(&mut o, D);
                b.fk = t(&mut o, HID, D);
                b.f0b = v(&mut o, HID);
                b.fv = t(&mut o, D, HID);
                b.f2b = v(&mut o, D);
            } else {
                b.mk = v(&mut o, D);
                b.mv = v(&mut o, D);
                b.mr = v(&mut o, D);
                b.decay = v(&mut o, D);
                b.first = v(&mut o, D);
                b.k = t(&mut o, D, D);
                b.v = t(&mut o, D, D);
                b.r = t(&mut o, D, D);
                b.o = t(&mut o, D, D);
                b.fmk = v(&mut o, D);
                b.fmr = v(&mut o, D);
                b.fk = t(&mut o, HID, D);
                b.fv = t(&mut o, D, HID);
                b.fr = t(&mut o, D, D);
            }
        }
        m.lnow = v(&mut o, D);
        m.lnob = v(&mut o, D);
        m.head = t(&mut o, n_codes, D);
        m.head_b = v(&mut o, n_codes);
        m
    }

    /// The preset's frame style in the file (16 f32), if it has one
    pub fn s_frame(&self, cl: usize) -> Option<usize> {
        self.presets[..self.np].iter().find(|p| p.0 as usize == cl).map(|p| p.1)
    }

    pub fn read_s_frame(&self, off: usize, out: &mut [f32; 16]) {
        vec_into(off, out);
    }

    /// `row(s, out)` fills segment s's input row; `done(s, logits)` gets its logits.
    pub fn run(&self, s: usize, mut row: impl FnMut(usize, &mut [f32]), mut done: impl FnMut(usize, &[f32])) {
        assert!(s <= MAX_SEG);
        let (x, h) = unsafe { (&mut (&mut *core::ptr::addr_of_mut!(X))[..s], &mut (&mut *core::ptr::addr_of_mut!(H))[..s]) };
        let mut r = [0.0f32; MAX_COLS];
        let mut t0 = [0.0f32; D];
        for (t, xt) in x.iter_mut().enumerate() {
            row(t, &mut r[..self.inp.cols]);
            lin(&self.inp, 0, Some(self.inp_b), &r[..self.inp.cols], &mut t0);
            ln(&t0, self.ln0w, self.ln0b, xt);
        }
        for b in &self.blocks[..self.nb] {
            if b.attn {
                self.attn(b, x, h);
            } else {
                self.rwkv(b, x, h);
            }
        }
        let mut lo = [0.0f32; 64];
        for (t, xt) in x.iter().enumerate() {
            ln(xt, self.lnow, self.lnob, &mut t0);
            lin(&self.head, 0, Some(self.head_b), &t0, &mut lo[..self.n_codes]);
            done(t, &lo[..self.n_codes]);
        }
    }

    #[inline(never)]
    fn rwkv(&self, b: &Blk, x: &mut [[f32; D]], h: &mut [[f32; 2 * D]]) {
        let s = x.len();
        for t in 0..s {
            ln(&x[t], b.ln1w, b.ln1b, &mut h[t][..D]);
        }
        let (mut mk, mut mv, mut mr, mut first, mut decay) = ([0.0f32; D], [0.0f32; D], [0.0f32; D], [0.0f32; D], [0.0f32; D]);
        vec_into(b.mk, &mut mk);
        vec_into(b.mv, &mut mv);
        vec_into(b.mr, &mut mr);
        vec_into(b.first, &mut first);
        vec_into(b.decay, &mut decay);
        let mix = |h: &[[f32; 2 * D]], t: usize, m: &[f32; D], out: &mut [f32; D]| {
            for i in 0..D {
                out[i] = h[t][i] * m[i] + if t > 0 { h[t - 1][i] } else { 0.0 } * (1.0 - m[i]);
            }
        };
        let (mut aa, mut bb, mut pp) = ([0.0f32; D], [0.0f32; D], [-1e30f32; D]);
        let (mut mx, mut kt, mut vt, mut rt, mut rw, mut out) = ([0.0f32; D], [0.0f32; D], [0.0f32; D], [0.0f32; D], [0.0f32; D], [0.0f32; D]);
        for t in 0..s {
            mix(h, t, &mk, &mut mx);
            lin(&b.k, 0, None, &mx, &mut kt);
            mix(h, t, &mv, &mut mx);
            lin(&b.v, 0, None, &mx, &mut vt);
            mix(h, t, &mr, &mut mx);
            lin(&b.r, 0, None, &mx, &mut rt);
            for i in 0..D {
                let ww = first[i] + kt[i];
                let p = pp[i].max(ww);
                let (e1, e2) = (libm::expf(pp[i] - p), libm::expf(ww - p));
                let wkv = (e1 * aa[i] + e2 * vt[i]) / (e1 * bb[i] + e2);
                let ww = pp[i] - libm::expf(decay[i]);
                let p = ww.max(kt[i]);
                let (e1, e2) = (libm::expf(ww - p), libm::expf(kt[i] - p));
                aa[i] = e1 * aa[i] + e2 * vt[i];
                bb[i] = e1 * bb[i] + e2;
                pp[i] = p;
                rw[i] = sigmoid(rt[i]) * wkv;
            }
            lin(&b.o, 0, None, &rw, &mut out);
            for i in 0..D {
                x[t][i] += out[i];
            }
        }
        for t in 0..s {
            ln(&x[t], b.ln2w, b.ln2b, &mut h[t][..D]);
        }
        let (mut fmk, mut fmr) = ([0.0f32; D], [0.0f32; D]);
        vec_into(b.fmk, &mut fmk);
        vec_into(b.fmr, &mut fmr);
        let mut kk = [0.0f32; HID];
        for t in 0..s {
            mix(h, t, &fmk, &mut mx);
            lin(&b.fk, 0, None, &mx, &mut kk);
            for a in kk.iter_mut() {
                let v = a.max(0.0);
                *a = v * v;
            }
            lin(&b.fv, 0, None, &kk, &mut vt);
            mix(h, t, &fmr, &mut mx);
            lin(&b.fr, 0, None, &mx, &mut rt);
            for i in 0..D {
                x[t][i] += sigmoid(rt[i]) * vt[i];
            }
        }
    }

    /// k and v of every segment up front; each segment's q from its own x, which is still unchanged at its turn
    #[inline(never)]
    fn attn(&self, b: &Blk, x: &mut [[f32; D]], h: &mut [[f32; 2 * D]]) {
        let s = x.len();
        let dh = D / self.heads;
        let sc = 1.0 / libm::sqrtf(dh as f32);
        let (mut n, mut q, mut att, mut out) = ([0.0f32; D], [0.0f32; D], [0.0f32; D], [0.0f32; D]);
        for t in 0..s {
            ln(&x[t], b.ln1w, b.ln1b, &mut n);
            lin(&b.k, D, Some(b.in_b), &n, &mut h[t][..2 * D]);
        }
        let mut ex = [0.0f32; MAX_SEG];
        let mut f = [0.0f32; HID];
        for i in 0..s {
            ln(&x[i], b.ln1w, b.ln1b, &mut n);
            lin(&b.k, 0, Some(b.in_b), &n, &mut q);
            for hd in 0..self.heads {
                let o = hd * dh;
                let mut mx = f32::NEG_INFINITY;
                for j in 0..s {
                    let d = q[o..o + dh].iter().zip(&h[j][o..o + dh]).fold(0.0f32, |a, (p, k)| a + p * k) * sc;
                    ex[j] = d;
                    mx = mx.max(d);
                }
                let mut z = 0.0f32;
                for e in ex[..s].iter_mut() {
                    *e = libm::expf(*e - mx);
                    z += *e;
                }
                for e in 0..dh {
                    att[o + e] = (0..s).fold(0.0f32, |a, j| a + ex[j] / z * h[j][D + o + e]);
                }
            }
            lin(&b.o, 0, Some(b.out_b), &att, &mut out);
            for c in 0..D {
                x[i][c] += out[c];
            }
            ln(&x[i], b.ln2w, b.ln2b, &mut n);
            lin(&b.fk, 0, Some(b.f0b), &n, &mut f);
            for a in f.iter_mut() {
                *a = gelu(*a);
            }
            lin(&b.fv, 0, Some(b.f2b), &f, &mut out);
            for c in 0..D {
                x[i][c] += out[c];
            }
        }
    }
}
