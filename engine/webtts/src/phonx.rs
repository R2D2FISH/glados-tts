//! PhonemeNet for webtts on x86 and aarch64: a copy of ttsrun's phon.rs (the board's, shared with pitchsim) with the same
//! arithmetic laid out for vectors. phon.rs stays the reference: the portable kernel set runs it, and the golden
//! reference comes from that. Everything here gives the same bits.
//!
//! What differs is only the layout. The int8 weights are expanded to f32 at load (an i8 converts to f32 exactly):
//! convolutions and the LSTM's input projections are packed in blocks of 8 output rows, [oc / 8][k][ic][8], and run
//! 8 rows x 8 tokens at a time; the LSTM's recurrent weights are transposed, [H][4H], so the recurrence runs across
//! the gates rather than along each gate's dot product. Every output still adds its terms in phon.rs's order (taps,
//! then input channels; the recurrence from 0 in input order) with a separate multiply and add.
//!
//! A change to phon.rs's arithmetic has to be made here too: `tests::matches_phon` and `glados-bench --golden` catch
//! a difference.

use crate::phon::{DIM, LP, MAX_TOK};

const H: usize = DIM / 2;
const DD_MAX: usize = 128;

struct Lay {
    s: Vec<f32>,
    b: Vec<f32>,
    w: Vec<f32>, // [oc / 8][k][ic][8]
}

struct Preset {
    cluster: usize,
    s_phon: Vec<f32>,
    dur: Vec<(Vec<f32>, Vec<f32>)>, // the duration blocks' scale and bias (FiLM folded in); their weights are shared
}

struct Bufs {
    a: Vec<f32>,
    c: Vec<f32>,
}

pub struct PhonX {
    n_tok: usize,
    emb_s: Vec<f32>,
    emb_q: Vec<i8>,
    enc: Vec<Lay>,
    lstm: Vec<(Lay, Vec<f32>, Vec<f32>)>, // ih; hh scale [4H]; hh weights transposed [H][4H]
    dd: usize,
    dur_in: Lay,
    dur_q: Vec<Vec<f32>>, // packed like Lay::w
    dur_w: Vec<f32>,
    dur_b: f32,
    presets: Vec<Preset>,
    bufs: Bufs,
    run: Run,
}

type Run = unsafe fn(&PhonX, &mut Bufs, &[u16], usize, &mut [u32], &mut [f32]);

fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}

struct Rd<'a> {
    b: &'a [u8],
    o: usize,
}
impl Rd<'_> {
    fn f(&mut self, n: usize) -> Vec<f32> {
        assert!(self.o + 4 * n <= self.b.len());
        let v = (0..n).map(|i| f32::from_le_bytes(self.b[self.o + 4 * i..self.o + 4 * i + 4].try_into().unwrap())).collect();
        self.o += 4 * n;
        v
    }
    fn q(&mut self, n: usize) -> Vec<i8> {
        assert!(self.o + n <= self.b.len());
        let v = self.b[self.o..self.o + n].iter().map(|&b| b as i8).collect();
        self.o += (n + 3) / 4 * 4;
        v
    }
}

/// [oc][ic][k] int8 -> [oc / 8][k][ic][8] f32
fn pack(q: &[i8], oc: usize, ic: usize, k: usize) -> Vec<f32> {
    let mut w = vec![0.0f32; oc * ic * k];
    for o in 0..oc {
        for i in 0..ic {
            for j in 0..k {
                w[((o / 8 * k + j) * ic + i) * 8 + o % 8] = q[(o * ic + i) * k + j] as f32;
            }
        }
    }
    w
}

impl PhonX {
    /// PHONW.BIN (phon_ref.write_phon), as phon.rs reads it. None where this layout doesn't fit (channels not in 8s),
    /// or when the kernels for it aren't there (the portable set, or not x86): phon.rs then runs.
    pub fn parse(b: &[u8]) -> Option<PhonX> {
        let run = pick()?;
        Self::parse_with(b, run)
    }

    fn parse_with(b: &[u8], run: Run) -> Option<PhonX> {
        assert_eq!(u32_at(b, 0), 0x4E4F4850, "PHON magic");
        let g = |k: usize| u32_at(b, 4 * k);
        let (n_tok, dim, n_enc, h, dd, n_dur, n_presets) = (g(1), g(2), g(3), g(4), g(5), g(6), g(7));
        if dim != DIM || h != H || dd > DD_MAX || dd % 8 != 0 {
            return None;
        }
        let mut r = Rd { b, o: 32 };
        let emb_s = r.f(n_tok);
        let emb_q = r.q(n_tok * DIM);
        let lay = |r: &mut Rd, oc: usize, ic: usize, k: usize| {
            let (s, b) = (r.f(oc), r.f(oc));
            Lay { s, b, w: pack(&r.q(oc * ic * k), oc, ic, k) }
        };
        let enc = (0..n_enc).map(|_| lay(&mut r, DIM, DIM, 3)).collect();
        let mut lstm = Vec::new();
        for _ in 0..2 {
            let (si, sh, bb) = (r.f(4 * H), r.f(4 * H), r.f(4 * H));
            let ih = Lay { s: si, b: bb, w: pack(&r.q(4 * H * DIM), 4 * H, DIM, 1) };
            let qh = r.q(4 * H * H);
            let mut wt = vec![0.0f32; H * 4 * H];
            for gt in 0..4 * H {
                for k in 0..H {
                    wt[k * 4 * H + gt] = qh[gt * H + k] as f32;
                }
            }
            lstm.push((ih, sh, wt));
        }
        let dur_in = lay(&mut r, dd, DIM, 1);
        let dur_q = (0..n_dur).map(|_| pack(&r.q(dd * dd * 3), dd, dd, 3)).collect();
        let (dur_w, dur_b) = (r.f(dd), r.f(1)[0]);
        let mut presets = Vec::new();
        for _ in 0..n_presets {
            let cluster = u32_at(b, r.o);
            r.o += 4;
            let s_phon = r.f(DIM);
            let dur = (0..n_dur).map(|_| (r.f(dd), r.f(dd))).collect();
            presets.push(Preset { cluster, s_phon, dur });
        }
        assert_eq!(r.o, b.len(), "PHONW size");
        let bufs = Bufs { a: vec![0.0; DIM * LP], c: vec![0.0; DD_MAX * LP] };
        Some(PhonX { n_tok, emb_s, emb_q, enc, lstm, dd, dur_in, dur_q, dur_w, dur_b, presets, bufs, run })
    }

    /// phon.rs's run: tokens + preset cluster -> durations into `dur`; returns the features, [DIM][LP] with token t
    /// at column t + 1.
    pub fn run(&mut self, tok: &[u16], cluster: usize, dur: &mut [u32]) -> Vec<f32> {
        assert!(tok.len() <= MAX_TOK && dur.len() >= tok.len());
        let mut feats = vec![0.0f32; DIM * LP];
        let mut bufs = core::mem::replace(&mut self.bufs, Bufs { a: vec![], c: vec![] });
        // run is one of pick()'s, which checked the CPU for its features
        unsafe { (self.run)(self, &mut bufs, tok, cluster, dur, &mut feats) };
        self.bufs = bufs;
        feats
    }
}

/// 8 output rows x 8 tokens from column f + 1: acc[r][m] = sum over taps j, then inputs i, of w * x (dot2x8_i8's
/// order). `w` is the rows' block, [k][ic][8].
#[inline(always)]
fn block(x: &[f32], ic: usize, w: &[f32], k: usize, f: usize) -> [[f32; 8]; 8] {
    let mut acc = [[0.0f32; 8]; 8];
    for j in 0..k {
        let col = f + j + 1 - k / 2; // k = 3: taps at t - 1, t, t + 1; k = 1: column t + 1
        let wj = &w[j * ic * 8..(j + 1) * ic * 8];
        for i in 0..ic {
            let xv: &[f32; 8] = x[i * LP + col..i * LP + col + 8].try_into().unwrap();
            let wv: &[f32; 8] = wj[i * 8..i * 8 + 8].try_into().unwrap();
            for r in 0..8 {
                for m in 0..8 {
                    acc[r][m] += wv[r] * xv[m];
                }
            }
        }
    }
    acc
}

/// phon.rs's conv: out[o][t] = act(W x + b) (+ x residual) for tokens 0..l, k = 1 or 3.
#[inline(always)]
fn conv<B: Fn(&[f32], usize, &[f32], usize, usize) -> [[f32; 8]; 8]>(block: &B, x: &[f32], ic: usize, out: &mut [f32], oc: usize, w: &[f32], s: &[f32], b: &[f32], k: usize, l: usize, residual: bool) {
    for f in (0..l).step_by(8) {
        for o in (0..oc).step_by(8) {
            let acc = block(x, ic, &w[o * k * ic..(o + 8) * k * ic], k, f);
            for (r, ar) in acc.iter().enumerate() {
                let o = o + r;
                for m in 0..8.min(l - f) {
                    let t = f + m + 1;
                    let y = ar[m] * s[o] + b[o];
                    out[o * LP + t] = if residual { x[o * LP + t] + y.max(0.0) } else { y };
                }
            }
        }
    }
}

/// The recurrence's sums: out[g] = sum over k of w[g][k] * h[k], from 0 in k order (wt is [H][4H]).
#[inline(always)]
fn recur(wt: &[f32], h: &[f32; H]) -> [f32; 4 * H] {
    let mut out = [0.0f32; 4 * H];
    for g0 in (0..4 * H).step_by(64) {
        let mut acc = [0.0f32; 64];
        for (k, &hk) in h.iter().enumerate() {
            let row: &[f32; 64] = wt[k * 4 * H + g0..k * 4 * H + g0 + 64].try_into().unwrap();
            for g in 0..64 {
                acc[g] += row[g] * hk;
            }
        }
        out[g0..g0 + 64].copy_from_slice(&acc);
    }
    out
}

/// block and recur in AVX intrinsics (the compiler doesn't keep the plain loops' accumulators in registers): the same
/// operations in the same order.
#[cfg(target_arch = "x86_64")]
mod avx {
    use super::{H, LP};
    use std::arch::x86_64::*;

    #[inline]
    #[target_feature(enable = "avx")]
    pub unsafe fn block(x: &[f32], ic: usize, w: &[f32], k: usize, f: usize) -> [[f32; 8]; 8] {
        let mut acc = [_mm256_setzero_ps(); 8];
        for j in 0..k {
            let col = f + j + 1 - k / 2;
            assert!((ic - 1) * LP + col + 8 <= x.len() && (j + 1) * ic * 8 <= w.len());
            let (xp, wp) = (x.as_ptr().add(col), w.as_ptr().add(j * ic * 8));
            for i in 0..ic {
                let xv = _mm256_loadu_ps(xp.add(i * LP));
                for r in 0..8 {
                    let wr = _mm256_broadcast_ss(&*wp.add(i * 8 + r));
                    acc[r] = _mm256_add_ps(acc[r], _mm256_mul_ps(wr, xv));
                }
            }
        }
        core::mem::transmute(acc)
    }

    #[inline]
    #[target_feature(enable = "avx")]
    pub unsafe fn recur(wt: &[f32], h: &[f32; H]) -> [f32; 4 * H] {
        assert!(wt.len() >= H * 4 * H);
        let mut out = [0.0f32; 4 * H];
        for g0 in (0..4 * H).step_by(64) {
            let mut acc = [_mm256_setzero_ps(); 8];
            for (k, &hk) in h.iter().enumerate() {
                let (hv, row) = (_mm256_set1_ps(hk), wt.as_ptr().add(k * 4 * H + g0));
                for v in 0..8 {
                    acc[v] = _mm256_add_ps(acc[v], _mm256_mul_ps(_mm256_loadu_ps(row.add(v * 8)), hv));
                }
            }
            for v in 0..8 {
                _mm256_storeu_ps(out.as_mut_ptr().add(g0 + v * 8), acc[v]);
            }
        }
        out
    }
}

/// block and recur in NEON (vmulq + vaddq, never the fused vfmaq): the same operations in the same order.
#[cfg(target_arch = "aarch64")]
mod neon {
    use super::{H, LP};
    use std::arch::aarch64::*;

    #[inline]
    pub unsafe fn block(x: &[f32], ic: usize, w: &[f32], k: usize, f: usize) -> [[f32; 8]; 8] {
        let mut acc = [[vdupq_n_f32(0.0); 2]; 8];
        for j in 0..k {
            let col = f + j + 1 - k / 2;
            assert!((ic - 1) * LP + col + 8 <= x.len() && (j + 1) * ic * 8 <= w.len());
            let (xp, wp) = (x.as_ptr().add(col), w.as_ptr().add(j * ic * 8));
            for i in 0..ic {
                let (x0, x1) = (vld1q_f32(xp.add(i * LP)), vld1q_f32(xp.add(i * LP + 4)));
                for r in 0..8 {
                    let wr = vld1q_dup_f32(wp.add(i * 8 + r));
                    acc[r][0] = vaddq_f32(acc[r][0], vmulq_f32(wr, x0));
                    acc[r][1] = vaddq_f32(acc[r][1], vmulq_f32(wr, x1));
                }
            }
        }
        core::mem::transmute(acc)
    }

    #[inline]
    pub unsafe fn recur(wt: &[f32], h: &[f32; H]) -> [f32; 4 * H] {
        assert!(wt.len() >= H * 4 * H);
        let mut out = [0.0f32; 4 * H];
        for g0 in (0..4 * H).step_by(64) {
            let mut acc = [vdupq_n_f32(0.0); 16];
            for (k, &hk) in h.iter().enumerate() {
                let (hv, row) = (vdupq_n_f32(hk), wt.as_ptr().add(k * 4 * H + g0));
                for v in 0..16 {
                    acc[v] = vaddq_f32(acc[v], vmulq_f32(vld1q_f32(row.add(v * 4)), hv));
                }
            }
            for v in 0..16 {
                vst1q_f32(out.as_mut_ptr().add(g0 + v * 4), acc[v]);
            }
        }
        out
    }
}

#[cfg(target_arch = "aarch64")]
unsafe fn run_neon(p: &PhonX, bf: &mut Bufs, tok: &[u16], cl: usize, dur: &mut [u32], fb: &mut [f32]) {
    run_body(|x, ic, w, k, f| unsafe { neon::block(x, ic, w, k, f) }, |wt, h| unsafe { neon::recur(wt, h) }, p, bf, tok, cl, dur, fb)
}

#[inline(always)]
fn sigmoid(a: f32) -> f32 {
    1.0 / (1.0 + libm::expf(-a))
}

#[inline(always)]
fn run_body<B, R>(block: B, recur: R, p: &PhonX, bf: &mut Bufs, tok: &[u16], cluster: usize, dur: &mut [u32], fb: &mut [f32])
where
    B: Fn(&[f32], usize, &[f32], usize, usize) -> [[f32; 8]; 8],
    R: Fn(&[f32], &[f32; H]) -> [f32; 4 * H],
{
    let l = tok.len();
    let pr = p.presets.iter().find(|q| q.cluster == cluster).expect("no PhonemeNet preset");
    let (a, c) = (&mut bf.a[..], &mut bf.c[..]);
    a.fill(0.0);
    c.fill(0.0);
    // embedding + the preset's offset
    for (t, &tk) in tok.iter().enumerate() {
        let tk = (tk as usize).min(p.n_tok - 1);
        for ch in 0..DIM {
            a[ch * LP + t + 1] = p.emb_q[tk * DIM + ch] as f32 * p.emb_s[tk] + pr.s_phon[ch];
        }
    }
    // conv blocks x + relu(bn(conv3 x)), A <-> B, an even count ending in A
    assert!(p.enc.len() % 2 == 0);
    for (i, e) in p.enc.iter().enumerate() {
        let (src, dst) = if i % 2 == 0 { (&*a, &mut *fb) } else { (&*fb, &mut *a) };
        conv(&block, src, DIM, dst, DIM, &e.w, &e.s, &e.b, 3, l, true);
    }
    // BiLSTM, residual: B = A + [h forward; h reverse]. B still holds the last conv block's output (phon.rs's too).
    for (d, (ih, sh, wt)) in p.lstm.iter().enumerate() {
        let mut gi = [[0.0f32; 8]; 4 * H];
        let (mut h, mut cs) = ([0.0f32; H], [0.0f32; H]);
        let groups = (l + 7) / 8;
        for gn in 0..groups {
            let f = if d == 0 { gn * 8 } else { (groups - 1 - gn) * 8 };
            for o in (0..4 * H).step_by(8) {
                let acc = block(a, DIM, &ih.w[o * DIM..(o + 8) * DIM], 1, f);
                for (r, ar) in acc.iter().enumerate() {
                    for m in 0..8 {
                        gi[o + r][m] = ar[m] * ih.s[o + r] + ih.b[o + r];
                    }
                }
            }
            for mi in 0..8 {
                let m = if d == 0 { mi } else { 7 - mi };
                let t = f + m;
                if t >= l {
                    continue;
                }
                // z[g] = gi + (sum over k of w[g][k] * h[k], from 0 in k order) * sh[g], 64 gates at a time
                let acc = recur(wt, &h);
                let mut z = [0.0f32; 4 * H];
                for g in 0..4 * H {
                    z[g] = gi[g][m] + acc[g] * sh[g];
                }
                for k in 0..H {
                    let (i, fg, gg, o) = (sigmoid(z[k]), sigmoid(z[H + k]), libm::tanhf(z[2 * H + k]), sigmoid(z[3 * H + k]));
                    cs[k] = fg * cs[k] + i * gg;
                    h[k] = o * libm::tanhf(cs[k]);
                    let ch = d * H + k;
                    fb[ch * LP + t + 1] = a[ch * LP + t + 1] + h[k];
                }
            }
        }
    }
    let dd = p.dd;
    // duration branch: 1x1 B -> C, blocks C <-> A, then the 1x1 output
    conv(&block, fb, DIM, c, dd, &p.dur_in.w, &p.dur_in.s, &p.dur_in.b, 1, l, false);
    for (i, (s, b)) in pr.dur.iter().enumerate() {
        let (src, dst) = if i % 2 == 0 { (&*c, &mut *a) } else { (&*a, &mut *c) };
        conv(&block, src, dd, dst, dd, &p.dur_q[i], s, b, 3, l, true);
    }
    let dsrc = if pr.dur.len() % 2 == 1 { &*a } else { &*c };
    for t in 0..l {
        let mut y = 0.0f32;
        for ch in 0..dd {
            y += p.dur_w[ch] * dsrc[ch * LP + t + 1];
        }
        dur[t] = (libm::rintf(libm::expf(y + p.dur_b)) as u32).max(1);
    }
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx")]
unsafe fn run_avx(p: &PhonX, bf: &mut Bufs, tok: &[u16], cl: usize, dur: &mut [u32], fb: &mut [f32]) {
    run_body(|x, ic, w, k, f| unsafe { avx::block(x, ic, w, k, f) }, |wt, h| unsafe { avx::recur(wt, h) }, p, bf, tok, cl, dur, fb)
}

// AVX2 and FMA only widen the integer side and allow fusing, which this code never asks for (Rust doesn't contract
// a * b + c): the same bits as run_avx.
#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,fma")]
unsafe fn run_avx2(p: &PhonX, bf: &mut Bufs, tok: &[u16], cl: usize, dur: &mut [u32], fb: &mut [f32]) {
    run_body(|x, ic, w, k, f| unsafe { avx::block(x, ic, w, k, f) }, |wt, h| unsafe { avx::recur(wt, h) }, p, bf, tok, cl, dur, fb)
}

#[allow(dead_code)]
unsafe fn run_base(p: &PhonX, bf: &mut Bufs, tok: &[u16], cl: usize, dur: &mut [u32], fb: &mut [f32]) {
    run_body(block, recur, p, bf, tok, cl, dur, fb)
}

fn pick() -> Option<Run> {
    #[cfg(target_arch = "x86_64")]
    match crate::kern::get().name {
        "avx" => return Some(run_avx),
        "avx2+fma" | "avx512" => return Some(run_avx2),
        _ => {}
    }
    #[cfg(target_arch = "aarch64")]
    if crate::kern::get().name == "neon" {
        return Some(run_neon);
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A random PHONW.BIN (phon_ref.write_phon's layout) through phon.rs and every version here: the same bits.
    #[test]
    fn matches_phon() {
        let mut s = 7u32;
        let mut next = || {
            s = s.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
            s
        };
        let (n_tok, n_enc, dd, n_dur, n_presets) = (40usize, 2usize, 48usize, 3usize, 2usize);
        let mut b: Vec<u8> = Vec::new();
        for v in [0x4E4F4850u32, n_tok as u32, DIM as u32, n_enc as u32, H as u32, dd as u32, n_dur as u32, n_presets as u32] {
            b.extend(v.to_le_bytes());
        }
        let mut f = |b: &mut Vec<u8>, n: usize, sc: f32| {
            for _ in 0..n {
                b.extend(((next() >> 8) as f32 / (1 << 24) as f32 * 2.0 * sc - sc).to_le_bytes());
            }
        };
        let q = |b: &mut Vec<u8>, n: usize, next: &mut dyn FnMut() -> u32| {
            for _ in 0..n {
                b.push((next() >> 24) as u8);
            }
            b.resize(b.len().next_multiple_of(4), 0);
        };
        let mut nx = {
            let mut s = 99u32;
            move || {
                s = s.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
                s
            }
        };
        f(&mut b, n_tok, 0.02);
        q(&mut b, n_tok * DIM, &mut nx);
        for _ in 0..n_enc {
            f(&mut b, 2 * DIM, 0.01);
            q(&mut b, DIM * DIM * 3, &mut nx);
        }
        for _ in 0..2 {
            f(&mut b, 3 * 4 * H, 0.004);
            q(&mut b, 4 * H * DIM, &mut nx);
            q(&mut b, 4 * H * H, &mut nx);
        }
        f(&mut b, 2 * dd, 0.003);
        q(&mut b, dd * DIM, &mut nx);
        for _ in 0..n_dur {
            q(&mut b, dd * dd * 3, &mut nx);
        }
        f(&mut b, dd + 1, 0.05);
        for p in 0..n_presets {
            b.extend((p as u32 * 3).to_le_bytes());
            f(&mut b, DIM + n_dur * 2 * dd, 0.01);
        }
        // phon.rs wants it 'static and 4-byte aligned
        let words: &'static mut [u32] = Box::leak(vec![0u32; b.len() / 4].into_boxed_slice());
        let bytes: &'static mut [u8] = unsafe { core::slice::from_raw_parts_mut(words.as_mut_ptr() as *mut u8, b.len()) };
        bytes.copy_from_slice(&b);
        let reference = crate::phon::Phon::parse(bytes);
        let mut runs: Vec<(&str, Run)> = vec![("base", run_base)];
        #[cfg(target_arch = "x86_64")]
        {
            if std::arch::is_x86_feature_detected!("avx") {
                runs.push(("avx", run_avx));
            }
            if std::arch::is_x86_feature_detected!("avx2") && std::arch::is_x86_feature_detected!("fma") {
                runs.push(("avx2", run_avx2));
            }
        }
        #[cfg(target_arch = "aarch64")]
        runs.push(("neon", run_neon));
        for (name, run) in runs {
            let mut px = PhonX::parse_with(bytes, run).unwrap();
            for (l, cl) in [(1usize, 0usize), (7, 3), (8, 0), (9, 3), (37, 0), (64, 3), (MAX_TOK, 0)] {
                let tok: Vec<u16> = (0..l).map(|i| ((i * 7 + l) % (n_tok + 3)) as u16).collect();
                let (mut d0, mut d1) = (vec![0u32; l], vec![0u32; l]);
                let f0 = reference.run(&tok, cl, &mut d0).to_vec();
                let f1 = px.run(&tok, cl, &mut d1);
                assert!(f0.iter().all(|v| v.is_finite()) && f0.iter().filter(|v| **v != 0.0).count() >= DIM * l, "a degenerate test model");
                assert_eq!(d0, d1, "{name}: durations, {l} tokens");
                for (i, (x, y)) in f0.iter().zip(&f1).enumerate() {
                    assert_eq!(x.to_bits(), y.to_bits(), "{name}: feature {i} of {l} tokens: {x} vs {y}");
                }
            }
        }
    }
}
