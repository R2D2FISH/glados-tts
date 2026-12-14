//! PhonemeNet on the CPU, shared by ttsrun (board) and pitchsim (QEMU accuracy check): tokens + preset -> aligned
//! features [DIM][L] and durations (teacher hops). A port of glados-tts tools/k210/phon_ref.py (int8 weights, one scale
//! per output row, f32 arithmetic; BatchNorm folded; the preset's StyleProj precomputed into PHONW.BIN).
//!
//! Activations are channel-major [C][LP] f32 with token t at column t + 1: column 0 and the columns past the line stay
//! zero, the k=3 convs' padding. Convs and the LSTM's input projections run 8 tokens at a time through dot2x8_i8;
//! the LSTM's recurrence is one token at a time. Three buffers ping-pong: the embedding and the conv blocks between
//! A and B (ending in A), the LSTM A -> B (the features, kept), the duration branch in C and A.
//!
//! webtts on x86 and aarch64 runs a copy laid out for vectors, engine/webtts/src/phonx.rs: a change to the arithmetic
//! here has to be made there too (its test and glados-bench --golden catch a difference).

use crate::pitch::dot2x8_i8;

pub const DIM: usize = 192;
const H: usize = DIM / 2; // LSTM hidden per direction
#[cfg(target_arch = "riscv64")]
const DD_MAX: usize = 48; // duration branch channels: 48 distilled (dur_distill.py), 128 the full branch
#[cfg(not(target_arch = "riscv64"))]
const DD_MAX: usize = 128;
const MAX_ENC: usize = 8;
const MAX_DUR: usize = 4;
const MAX_PRESETS: usize = 8;
pub const MAX_TOK: usize = 256;
pub const LP: usize = MAX_TOK + 8; // column 0 padding, 8-token groups read up to 2 columns past the last group

#[repr(C, align(64))]
struct Bufs {
    a: [f32; DIM * LP],
    b: [f32; DIM * LP], // features
    c: [f32; DD_MAX * LP],
}
static mut BUF: Bufs = Bufs { a: [0.0; DIM * LP], b: [0.0; DIM * LP], c: [0.0; DD_MAX * LP] };

#[derive(Clone, Copy)]
struct Layer {
    s: &'static [f32], // [oc] row scales
    b: &'static [f32], // [oc]
    q: &'static [i8],  // [oc][ic][k]
}
const EMPTY: Layer = Layer { s: &[], b: &[], q: &[] };

#[derive(Clone, Copy)]
struct Preset {
    cluster: usize,
    s_phon: &'static [f32],      // [DIM]
    dur: [Layer; MAX_DUR],       // the duration blocks, their scale and bias with the FiLM folded in
}

pub struct Phon {
    n_tok: usize,
    emb_s: &'static [f32],
    emb_q: &'static [i8],
    n_enc: usize,
    enc: [Layer; MAX_ENC],
    lstm: [(Layer, &'static [f32], &'static [i8]); 2], // (ih: scale, bias, q [4H][DIM]; hh scale [4H]; hh q [4H][H])
    dd: usize,
    dur_in: Layer,
    n_dur: usize,
    dur_w: &'static [f32],
    dur_b: f32,
    n_presets: usize,
    presets: [Preset; MAX_PRESETS],
}

fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}

struct Rd {
    b: &'static [u8],
    o: usize,
}
impl Rd {
    fn f(&mut self, n: usize) -> &'static [f32] {
        assert!((self.b.as_ptr() as usize + self.o) % 4 == 0 && self.o + 4 * n <= self.b.len());
        let v = unsafe { core::slice::from_raw_parts(self.b.as_ptr().add(self.o) as *const f32, n) };
        self.o += 4 * n;
        v
    }
    fn q(&mut self, n: usize) -> &'static [i8] {
        assert!(self.o + n <= self.b.len());
        let v = unsafe { core::slice::from_raw_parts(self.b.as_ptr().add(self.o) as *const i8, n) };
        self.o += (n + 3) / 4 * 4;
        v
    }
}

#[inline(always)]
fn sigmoid(a: f32) -> f32 {
    1.0 / (1.0 + libm::expf(-a))
}

/// out[o][t] = act(W x + b) (+ x residual) for tokens 0..l, k = 1 or 3, rows two at a time.
fn conv(x: &[f32], ic: usize, out: &mut [f32], oc: usize, q: &[i8], s: &[f32], b: &[f32], k: usize, l: usize, residual: bool) {
    for f in (0..l).step_by(8) {
        for o in (0..oc).step_by(2) {
            let (mut a0, mut a1) = ([0.0f32; 8], [0.0f32; 8]);
            for j in 0..k {
                let col = f + j + 1 - k / 2; // k = 3: taps at t - 1, t, t + 1 (columns t .. t + 2); k = 1: column t + 1
                dot2x8_i8(x[col..].as_ptr(), LP * 4, q[o * ic * k + j..].as_ptr(), q[(o + 1) * ic * k + j..].as_ptr(), k, ic, &mut a0, &mut a1);
            }
            for m in 0..8.min(l - f) {
                let t = f + m + 1;
                let (y0, y1) = (a0[m] * s[o] + b[o], a1[m] * s[o + 1] + b[o + 1]);
                if residual {
                    out[o * LP + t] = x[o * LP + t] + y0.max(0.0);
                    out[(o + 1) * LP + t] = x[(o + 1) * LP + t] + y1.max(0.0);
                } else {
                    out[o * LP + t] = y0;
                    out[(o + 1) * LP + t] = y1;
                }
            }
        }
    }
}

impl Phon {
    /// PHONW.BIN (phon_ref.write_phon), 4-byte aligned.
    pub fn parse(b: &'static [u8]) -> Phon {
        assert_eq!(u32_at(b, 0), 0x4E4F4850, "PHON magic");
        let g = |k: usize| u32_at(b, 4 * k);
        let (n_tok, dim, n_enc, h, dd, n_dur, n_presets) = (g(1), g(2), g(3), g(4), g(5), g(6), g(7));
        assert!(dim == DIM && h == H && dd <= DD_MAX && n_enc <= MAX_ENC && n_dur <= MAX_DUR && n_presets <= MAX_PRESETS, "PhonemeNet built for dim {DIM}, duration channels <= {DD_MAX}");
        let mut r = Rd { b, o: 32 };
        let emb_s = r.f(n_tok);
        let emb_q = r.q(n_tok * DIM);
        let mut enc = [EMPTY; MAX_ENC];
        for e in enc[..n_enc].iter_mut() {
            *e = Layer { s: r.f(DIM), b: r.f(DIM), q: r.q(DIM * DIM * 3) };
        }
        let mut dir = || {
            let (si, sh, bb) = (r.f(4 * H), r.f(4 * H), r.f(4 * H));
            (Layer { s: si, b: bb, q: r.q(4 * H * DIM) }, sh, r.q(4 * H * H))
        };
        let lstm = [dir(), dir()];
        let dur_in = Layer { s: r.f(dd), b: r.f(dd), q: r.q(dd * DIM) };
        let mut dur_q = [&[][..]; MAX_DUR];
        for d in dur_q[..n_dur].iter_mut() {
            *d = r.q(dd * dd * 3);
        }
        let (dur_w, dur_b) = (r.f(dd), r.f(1)[0]);
        let mut presets = [Preset { cluster: usize::MAX, s_phon: &[], dur: [EMPTY; MAX_DUR] }; MAX_PRESETS];
        for p in presets[..n_presets].iter_mut() {
            p.cluster = u32_at(b, r.o);
            r.o += 4;
            p.s_phon = r.f(DIM);
            for i in 0..n_dur {
                p.dur[i] = Layer { s: r.f(dd), b: r.f(dd), q: dur_q[i] };
            }
        }
        assert_eq!(r.o, b.len(), "PHONW size");
        Phon { n_tok, emb_s, emb_q, n_enc, enc, lstm, dd, dur_in, n_dur, dur_w, dur_b, n_presets, presets }
    }

    pub fn has_preset(&self, cluster: usize) -> bool {
        self.presets[..self.n_presets].iter().any(|p| p.cluster == cluster)
    }

    /// tokens + preset cluster -> durations (teacher hops: round(exp(log dur)), at least 1) into `dur`; returns the
    /// features, [DIM][LP] with token t at column t + 1 (valid until the next run).
    pub fn run(&self, tok: &[u16], cluster: usize, dur: &mut [u32]) -> &'static [f32] {
        let l = tok.len();
        assert!(l <= MAX_TOK && dur.len() >= l);
        let p = self.presets[..self.n_presets].iter().find(|p| p.cluster == cluster).expect("no PhonemeNet preset");
        let bf = unsafe { &mut *core::ptr::addr_of_mut!(BUF) };
        bf.a.fill(0.0);
        bf.b.fill(0.0);
        bf.c.fill(0.0);
        // embedding + the preset's offset
        for (t, &tk) in tok.iter().enumerate() {
            let tk = (tk as usize).min(self.n_tok - 1);
            for c in 0..DIM {
                bf.a[c * LP + t + 1] = self.emb_q[tk * DIM + c] as f32 * self.emb_s[tk] + p.s_phon[c];
            }
        }
        // conv blocks x + relu(bn(conv3 x)), A <-> B, an even count ending in A
        assert!(self.n_enc % 2 == 0);
        for (i, e) in self.enc[..self.n_enc].iter().enumerate() {
            let (src, dst) = if i % 2 == 0 { (&bf.a[..], &mut bf.b[..]) } else { (&bf.b[..], &mut bf.a[..]) };
            conv(src, DIM, dst, DIM, e.q, e.s, e.b, 3, l, true);
        }
        // BiLSTM, residual: B = A + [h forward; h reverse]
        for (d, (ih, sh, qh)) in self.lstm.iter().enumerate() {
            let mut gi = [[0.0f32; 8]; 4 * H];
            let (mut h, mut c) = ([0.0f32; H], [0.0f32; H]);
            let groups = (l + 7) / 8;
            for gn in 0..groups {
                let f = if d == 0 { gn * 8 } else { (groups - 1 - gn) * 8 };
                for o in (0..4 * H).step_by(2) {
                    let (mut a0, mut a1) = ([0.0f32; 8], [0.0f32; 8]);
                    dot2x8_i8(bf.a[f + 1..].as_ptr(), LP * 4, ih.q[o * DIM..].as_ptr(), ih.q[(o + 1) * DIM..].as_ptr(), 1, DIM, &mut a0, &mut a1);
                    for m in 0..8 {
                        gi[o][m] = a0[m] * ih.s[o] + ih.b[o];
                        gi[o + 1][m] = a1[m] * ih.s[o + 1] + ih.b[o + 1];
                    }
                }
                for mi in 0..8 {
                    let m = if d == 0 { mi } else { 7 - mi };
                    let t = f + m;
                    if t >= l {
                        continue;
                    }
                    let mut z = [0.0f32; 4 * H];
                    for (g, zg) in z.iter_mut().enumerate() {
                        let row = &qh[g * H..(g + 1) * H];
                        let acc = row.iter().zip(&h).fold(0.0f32, |a, (&w, &x)| a + w as f32 * x);
                        *zg = gi[g][m] + acc * sh[g];
                    }
                    for k in 0..H {
                        let (i, fg, gg, o) = (sigmoid(z[k]), sigmoid(z[H + k]), libm::tanhf(z[2 * H + k]), sigmoid(z[3 * H + k]));
                        c[k] = fg * c[k] + i * gg;
                        h[k] = o * libm::tanhf(c[k]);
                        let ch = d * H + k;
                        bf.b[ch * LP + t + 1] = bf.a[ch * LP + t + 1] + h[k];
                    }
                }
            }
        }
        let dd = self.dd;
        // duration branch: 1x1 B -> C, blocks C <-> A, then the 1x1 output
        conv(&bf.b, DIM, &mut bf.c, dd, self.dur_in.q, self.dur_in.s, self.dur_in.b, 1, l, false);
        for i in 0..self.n_dur {
            let ly = p.dur[i];
            let (src, dst) = if i % 2 == 0 { (&bf.c[..], &mut bf.a[..]) } else { (&bf.a[..], &mut bf.c[..]) };
            conv(src, dd, dst, dd, ly.q, ly.s, ly.b, 3, l, true);
        }
        let d = if self.n_dur % 2 == 1 { &bf.a[..] } else { &bf.c[..] };
        for t in 0..l {
            let mut y = 0.0f32;
            for c in 0..dd {
                y += self.dur_w[c] * d[c * LP + t + 1];
            }
            dur[t] = (libm::rintf(libm::expf(y + self.dur_b)) as u32).max(1);
        }
        &bf.b
    }
}
