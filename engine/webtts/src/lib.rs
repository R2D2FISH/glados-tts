//! webtts: ttsrun's pipeline off the board, for the browser (wasm32) and a native check against tts_export's reference
//! audio. The CPU stages are ttsrun's own modules (phon.rs, pitch.rs, maps.rs) and the g2p crate; the KPU chains run in
//! kpu_emu over an AI SRAM image; prep and render_line are main.rs's, on one thread.
//!
//! Files are the export's /TTS card files (tts_export --full): G2P.BIN, DEC.KPN, DECQ.BIN, F0Pc.KPN + F0Qc.BIN,
//! HEAD8.BIN, TUNEG.BIN, PHONW.BIN.
#[path = "../../ttsrun/src/maps.rs"]
mod maps;
#[path = "../../ttsrun/src/phon.rs"]
mod phon;
#[path = "../../ttsrun/src/pitch.rs"]
mod pitch;
#[path = "../../ui/src/reveal.rs"]
#[allow(dead_code)]
mod reveal;
pub mod kpu_emu;
pub mod native;
pub mod melody;
pub mod kern;

use k210::kpu;
use kpu_emu::{Chain, Scratch};

const NFFT: usize = 512;
const HALF: usize = NFFT / 2;
const BINS: usize = 257;
const CH: usize = 384;
const OUT: usize = 4 * BINS;
const FB: usize = 8;
const MAX_T: usize = 2100;
const MAX_FRAMES: usize = 880;
pub const HOP: usize = 256;
pub const SR: usize = 24_000;
const NOISE_SEED: u32 = 0x9E37_79B9;
pub const N_PRESETS: usize = 8;
const STREAM_TOK: usize = 140;

fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}
fn f32_at(b: &[u8], o: usize) -> f32 {
    f32::from_le_bytes(b[o..o + 4].try_into().unwrap())
}
/// A file kept for the program's life, 8-byte aligned (the parsers cast into it).
pub fn leak(b: &[u8]) -> &'static [u8] {
    let mut v = vec![0u64; b.len().div_ceil(8)];
    let p = v.as_mut_ptr() as *mut u8;
    unsafe { core::ptr::copy_nonoverlapping(b.as_ptr(), p, b.len()) };
    let s = unsafe { core::slice::from_raw_parts(p, b.len()) };
    core::mem::forget(v);
    s
}

// ---- maths (main.rs's; fsqrt is the plain sqrt here) ----
#[inline(always)]
fn fsqrt(x: f32) -> f32 {
    x.sqrt()
}
#[inline(always)]
fn roundf(x: f32) -> f32 {
    libm::floorf(x + 0.5)
}
#[inline(always)]
fn exp_fast(x: f32) -> f32 {
    let x = x.clamp(-87.0, 88.0);
    let n = roundf(x * core::f32::consts::LOG2_E);
    let f = x - n * 0.693_145_75 - n * 1.428_606_8e-6;
    let p = 1.0 + f * (1.0 + f * (0.5 + f * (1.0 / 6.0 + f * (1.0 / 24.0 + f * (1.0 / 120.0 + f * (1.0 / 720.0))))));
    p * f32::from_bits((((n as i32) + 127) as u32) << 23)
}
#[inline(always)]
fn sincos_fast(x: f32) -> (f32, f32) {
    let k = roundf(x * core::f32::consts::FRAC_2_PI);
    let r = ((x - k * 1.570_312_5) - k * 4.837_513e-4) - k * 7.549_79e-8;
    let r2 = r * r;
    let s = r + r * r2 * (-1.0 / 6.0 + r2 * (1.0 / 120.0 + r2 * (-1.0 / 5040.0 + r2 * (1.0 / 362_880.0))));
    let c = 1.0 + r2 * (-0.5 + r2 * (1.0 / 24.0 + r2 * (-1.0 / 720.0 + r2 * (1.0 / 40320.0))));
    match (k as i32) & 3 {
        0 => (s, c),
        1 => (c, -s),
        2 => (-s, -c),
        _ => (-c, s),
    }
}
#[inline(always)]
fn sin_f64(x: f64) -> f64 {
    let k = libm::floor(x * core::f64::consts::FRAC_2_PI + 0.5);
    let r = (x - k * 1.570_796_326_734_125_6) - k * 6.077_100_506_506_192e-11;
    let r2 = r * r;
    let s = r * (1.0 + r2 * (-1.0 / 6.0 + r2 * (1.0 / 120.0 + r2 * (-1.0 / 5040.0 + r2 * (1.0 / 362_880.0
        + r2 * (-1.0 / 39_916_800.0 + r2 * (1.0 / 6_227_020_800.0 + r2 * (-1.0 / 1_307_674_368_000.0))))))));
    let c = 1.0 + r2 * (-0.5 + r2 * (1.0 / 24.0 + r2 * (-1.0 / 720.0 + r2 * (1.0 / 40320.0 + r2 * (-1.0 / 3_628_800.0
        + r2 * (1.0 / 479_001_600.0 + r2 * (-1.0 / 87_178_291_200.0 + r2 * (1.0 / 20_922_789_888_000.0))))))));
    match (k as i64) & 3 {
        0 => s,
        1 => c,
        2 => -s,
        _ => -c,
    }
}
#[inline(always)]
fn noise_phase(i: u32) -> f32 {
    let mut h = i.wrapping_add(NOISE_SEED);
    h ^= h >> 16;
    h = h.wrapping_mul(0x7FEB_352D);
    h ^= h >> 15;
    h = h.wrapping_mul(0x846C_A68B);
    h ^= h >> 16;
    (h >> 8) as f32 * (core::f32::consts::TAU / 16_777_216.0)
}

// ---- real FFT pair (main.rs) ----
struct Fft {
    tw: [(f32, f32); HALF / 2],
    rev: [u16; HALF],
    rt: [(f32, f32); HALF + 1],
}

impl Fft {
    fn new() -> Self {
        let mut f = Fft { tw: [(0.0, 0.0); HALF / 2], rev: [0; HALF], rt: [(0.0, 0.0); HALF + 1] };
        for k in 0..HALF / 2 {
            let a = -2.0 * core::f64::consts::PI * k as f64 / HALF as f64;
            f.tw[k] = (libm::cos(a) as f32, libm::sin(a) as f32);
        }
        let bits = HALF.trailing_zeros();
        for i in 0..HALF {
            f.rev[i] = ((i as u32).reverse_bits() >> (32 - bits)) as u16;
        }
        for k in 0..=HALF {
            let a = -2.0 * core::f64::consts::PI * k as f64 / NFFT as f64;
            f.rt[k] = (libm::cos(a) as f32, libm::sin(a) as f32);
        }
        f
    }

    fn cfft(&self, re: &mut [f32; HALF], im: &mut [f32; HALF], inv: bool) {
        for i in 0..HALF {
            let j = self.rev[i] as usize;
            if j > i {
                re.swap(i, j);
                im.swap(i, j);
            }
        }
        let mut len = 2;
        while len <= HALF {
            let step = HALF / len;
            for s in (0..HALF).step_by(len) {
                for k in 0..len / 2 {
                    let (wr, wi0) = self.tw[k * step];
                    let wi = if inv { -wi0 } else { wi0 };
                    let (a, b) = (s + k, s + k + len / 2);
                    let tr = re[b] * wr - im[b] * wi;
                    let ti = re[b] * wi + im[b] * wr;
                    re[b] = re[a] - tr;
                    im[b] = im[a] - ti;
                    re[a] += tr;
                    im[a] += ti;
                }
            }
            len <<= 1;
        }
    }

    fn rfft(&self, x: &[f32; NFFT], xr: &mut [f32; BINS], xi: &mut [f32; BINS]) {
        let (mut zr, mut zi) = ([0.0f32; HALF], [0.0f32; HALF]);
        for n in 0..HALF {
            zr[n] = x[2 * n];
            zi[n] = x[2 * n + 1];
        }
        self.cfft(&mut zr, &mut zi, false);
        for k in 0..=HALF {
            let (ar, ai) = (zr[k % HALF], zi[k % HALF]);
            let (br, bi) = (zr[(HALF - k) % HALF], -zi[(HALF - k) % HALF]);
            let (er, ei) = (0.5 * (ar + br), 0.5 * (ai + bi));
            let (dr, di) = (0.5 * (ar - br), 0.5 * (ai - bi));
            let (or_, oi) = (di, -dr);
            let (wr, wi) = self.rt[k];
            xr[k] = er + or_ * wr - oi * wi;
            xi[k] = ei + or_ * wi + oi * wr;
        }
    }

    fn irfft(&self, xr: &[f32; BINS], xi: &[f32; BINS], x: &mut [f32; NFFT]) {
        let (mut zr, mut zi) = ([0.0f32; HALF], [0.0f32; HALF]);
        for k in 0..HALF {
            let (ar, ai) = (xr[k], xi[k]);
            let (br, bi) = (xr[HALF - k], -xi[HALF - k]);
            let (er, ei) = (0.5 * (ar + br), 0.5 * (ai + bi));
            let (dr, di) = (0.5 * (ar - br), 0.5 * (ai - bi));
            let (wr, wi) = (self.rt[k].0, -self.rt[k].1);
            let (or_, oi) = (dr * wr - di * wi, dr * wi + di * wr);
            zr[k] = er - oi;
            zi[k] = ei + or_;
        }
        self.cfft(&mut zr, &mut zi, true);
        let s = 1.0 / HALF as f32;
        for n in 0..HALF {
            x[2 * n] = zr[n] * s;
            x[2 * n + 1] = zi[n] * s;
        }
    }
}

struct F0Net {
    chain: Chain,
    halo: usize,
    scale: f64,
    zp: f64,
    out_scale: [f32; 3],
    out_shift: [f32; 3],
    in_scale: Vec<f32>,
    iq_scale: f32,
    iq_zp: u32,
}

impl F0Net {
    fn read(&self, h: usize, t: usize, raw: &mut [f32]) {
        let (w, halo) = (self.chain.w, self.halo);
        let s = w - 2 * halo;
        let base = kpu::line_ptr(self.chain.dst);
        for i in 0..t {
            let row = (if i < s + halo { 0 } else { (i - halo) / s }).min(h - 1);
            let col = i - row * s;
            for c in 0..3 {
                let q = unsafe { *base.add(kpu::offset(c, row, col, h, w)) } as f64;
                raw[c * t + i] = (((q - self.zp) / self.scale - self.out_shift[c] as f64) / self.out_scale[c] as f64) as f32;
            }
        }
    }
}

/// Where prep's time goes (the native path), summed over calls: feature `timing` (host builds; the bench reads it).
#[derive(Default, Clone)]
pub struct Timing {
    pub ns: [u64; 5],
    #[cfg(feature = "timing")]
    last: Option<std::time::Instant>,
}

impl Timing {
    pub const STAGES: [&'static str; 5] = ["phonemenet+maps", "melody", "f0net", "tunegru", "decoder"];
    #[inline]
    fn start(&mut self) {
        #[cfg(feature = "timing")]
        {
            self.last = Some(std::time::Instant::now());
        }
    }
    #[inline]
    fn lap(&mut self, _i: usize) {
        #[cfg(feature = "timing")]
        if let Some(l) = self.last {
            let n = std::time::Instant::now();
            self.ns[_i] += (n - l).as_nanos() as u64;
            self.last = Some(n);
        }
    }
}

/// A prepared line: the decoder's input map is in the AI SRAM.
pub struct Prepped {
    pub t: usize,
    pub h: usize,
    pub f0e: Vec<f32>, // [3][t], tuned
    pub tok: Vec<u16>,
    pub dur: Vec<u32>, // PhonemeNet's durations (teacher hops, 25 ms)
    pub dec: Option<Vec<f32>>, // native backend: the decoder's output [t][CH] (else it is in the AI SRAM)
}

/// Another runner for the native conv chains (Core ML on Apple silicon): `file` names the chain (WDEC.BIN, WF0Pc.BIN,
/// WF0Lc.BIN), x is [t][c_in]; returns [t][c_out], or None to leave the chain to native.rs.
pub trait Accel: Send {
    fn run(&self, file: &str, x: &[f32], t: usize) -> Option<Vec<f32>>;
    /// Prepares one more shape ahead of use, when idle; false once nothing is left to prepare.
    fn warm(&self) -> bool {
        false
    }
}

pub struct Engine {
    pub accel: Option<Box<dyn Accel>>,
    phon: phon::Phon,
    tune: pitch::TuneG,
    f0nets: Vec<Option<F0Net>>,
    dec: Chain,
    halo: usize,
    zp: f32,
    inv_scale: f32,
    inv_out: Vec<f32>,
    in_f0: [f32; 3],
    dec_ins: Vec<f32>,
    iq_scale: f32,
    iq_zp: u32,
    hq: &'static [i8], // head projection [OUT][CH] int8, or [OUT][rank] after the low-rank head's first factor
    hdown: Option<(&'static [i8], Vec<f32>, usize)>, // low-rank head (HEA9): first factor [rank][CH] int8, row scales, rank
    hs: Vec<f32>,
    hb: Vec<f32>,
    dw: Vec<f32>,
    dwb: Vec<f32>,
    fft: Fft,
    win: [f32; NFFT],
    scratch: Scratch,
    /// debug (webcheck): the last F0Net input map, as built
    pub f0_map: Vec<u8>,
    /// debug (webcheck): the last native F0Net output, [3][t]
    pub raw: Vec<f32>,
    /// the web target's own nets (WF0Pc.BIN, WDEC.BIN): used when present, the KPU chains otherwise
    wf0: Vec<Option<native::Net>>,
    wdec: Option<native::Net>,
    /// the word melody (MELO.BIN) and its level-conditioned F0Nets (WF0Lc.BIN); used when present and `use_melody`
    pub melody: Option<melody::Melody>,
    wf0l: Vec<Option<native::Net>>,
    pub use_melody: bool,
    /// word-level sampling temperature (melody::MELODY_TEMP; 0 = the old greedy picks), seeded per line
    pub melody_temp: f32,
    /// debug (webcheck): run F0Net on this map instead of the built one
    pub f0_map_override: Option<Vec<u8>>,
    /// debug (webcheck): TuneGRU's input codes [t][p], as read from the decoder map
    pub codes: Vec<u8>,
    /// prep's per-stage time (feature `timing`)
    pub timing: Timing,
}

impl Engine {
    /// `file(name)`: the card file's bytes.
    pub fn new(file: &dyn Fn(&str) -> Option<&'static [u8]>) -> Engine {
        // DECQ.BIN (the decoder input's quantization) is read either way: TuneGRU reads the features as its codes
        let q = file("DECQ.BIN").expect("DECQ.BIN");
        assert_eq!(u32_at(q, 0), 0x51434544, "DECQ magic");
        let (w, halo, c_in) = (u32_at(q, 4), u32_at(q, 8), u32_at(q, 12));
        // the KPU decoder, unless the native one replaces it (an empty chain of DECQ's shape then)
        let dec = match file("DEC.KPN") {
            Some(b) => Chain::parse(b),
            None => Chain { layers: vec![], blob: vec![], src: 0, dst: 0, c_in, c_out: CH, h_max: 0, w },
        };
        assert!(dec.c_out == CH && w == dec.w && c_in == dec.c_in && u32_at(q, 16) == CH && q.len() == 28 + 4 * CH + 4 * c_in + 8);
        let scale = f32_at(q, 20);
        let zp = u32_at(q, 24) as f32;
        let inv_out = (0..CH).map(|c| 1.0 / f32_at(q, 28 + 4 * c)).collect();
        let io = 28 + 4 * CH;
        let in_f0 = [f32_at(q, io + 4 * (c_in - 3)), f32_at(q, io + 4 * (c_in - 2)), f32_at(q, io + 4 * (c_in - 1))];
        let (iq_scale, iq_zp) = (f32_at(q, io + 4 * c_in), u32_at(q, io + 4 * c_in + 4) as u32);
        let dec_ins = (0..c_in).map(|k| f32_at(q, io + 4 * k)).collect();
        let mut f0nets: Vec<Option<F0Net>> = (0..N_PRESETS).map(|_| None).collect();
        for (c, slot) in f0nets.iter_mut().enumerate() {
            let (Some(kn), Some(qn)) = (file(&format!("F0P{c}.KPN")), file(&format!("F0Q{c}.BIN"))) else { continue };
            let chain = Chain::parse(kn);
            assert_eq!(u32_at(qn, 0), 0x3251_3046, "F0Q2 magic");
            assert!(u32_at(qn, 4) == chain.w && u32_at(qn, 12) == chain.c_in && chain.c_out == 3 && qn.len() == 48 + 4 * chain.c_in + 8);
            let g = |k: usize| f32_at(qn, 24 + 4 * k);
            let in_scale = (0..chain.c_in).map(|k| f32_at(qn, 48 + 4 * k)).collect();
            let (iq_scale, iq_zp) = (f32_at(qn, 48 + 4 * chain.c_in), u32_at(qn, 52 + 4 * chain.c_in) as u32);
            *slot = Some(F0Net { halo: u32_at(qn, 8), scale: f32_at(qn, 16) as f64, zp: u32_at(qn, 20) as f64,
                                 out_scale: [g(0), g(1), g(2)], out_shift: [g(3), g(4), g(5)], in_scale, iq_scale, iq_zp, chain });
        }
        // the head: 'HEA8' (full int8 projection) or 'HEA9' (low rank: CH -> rank -> OUT, both int8; tts_export.py)
        let hw = file("HEAD8.BIN").expect("HEAD8.BIN");
        assert!(u32_at(hw, 4) == CH && u32_at(hw, 8) == BINS && u32_at(hw, 12) == 2);
        let fs = |o: usize, n: usize| (0..n).map(|k| f32_at(hw, o + 4 * k)).collect::<Vec<f32>>();
        let i8s = |o: usize, n: usize| unsafe { core::slice::from_raw_parts(hw.as_ptr().add(o) as *const i8, n) };
        // d0: the depthwise taps, s0: the projection's row scales then biases
        let (d0, s0, hq, hdown) = match u32_at(hw, 0) {
            0x38414548 => {
                let qo = (16 + CH * 16 + OUT * 8 + 63) / 64 * 64;
                assert_eq!(hw.len(), qo + OUT * CH, "HEAD8 size");
                (16, 16 + CH * 16, i8s(qo, OUT * CH), None)
            }
            0x39414548 => {
                let rank = u32_at(hw, 16);
                assert!(rank % 2 == 0);
                let so = 20 + CH * 16;
                let qo = (so + rank * 4 + OUT * 8 + 63) / 64 * 64;
                let po = (qo + rank * CH + 63) / 64 * 64;
                assert_eq!(hw.len(), po + OUT * rank, "HEAD8 size");
                (20, so + rank * 4, i8s(po, OUT * rank), Some((i8s(qo, rank * CH), fs(so, rank), rank)))
            }
            _ => panic!("HEAD8.BIN magic"),
        };
        let mut win = [0.0f32; NFFT];
        for (k, w) in win.iter_mut().enumerate() {
            *w = (0.5 - 0.5 * libm::cos(2.0 * core::f64::consts::PI * k as f64 / NFFT as f64)) as f32;
        }
        Engine {
            accel: None,
            phon: phon::Phon::parse(file("PHONW.BIN").expect("PHONW.BIN")),
            tune: pitch::TuneG::parse(file("TUNEG.BIN").expect("TUNEG.BIN")),
            f0nets, dec, halo, zp, inv_scale: 1.0 / scale, inv_out, in_f0, dec_ins, iq_scale, iq_zp, hq, hdown,
            dw: fs(d0, CH * 3), dwb: fs(d0 + CH * 12, CH), hs: fs(s0, OUT), hb: fs(s0 + OUT * 4, OUT),
            fft: Fft::new(), win, scratch: Scratch::default(), f0_map: vec![], raw: vec![],
            wf0: (0..N_PRESETS).map(|c| file(&format!("WF0P{c}.BIN")).map(native::Net::parse)).collect(),
            wdec: file("WDEC.BIN").map(native::Net::parse),
            melody: file("MELO.BIN").map(melody::Melody::parse),
            wf0l: (0..N_PRESETS).map(|c| file(&format!("WF0L{c}.BIN")).map(native::Net::parse)).collect(),
            use_melody: true, melody_temp: melody::MELODY_TEMP, f0_map_override: None, codes: vec![], timing: Timing::default(),
        }
    }

    pub fn native(&self) -> bool {
        self.wdec.is_some()
    }

    pub fn has_preset(&self, cl: usize) -> bool {
        cl < N_PRESETS && (if self.native() { self.wf0[cl].is_some() } else { self.f0nets[cl].is_some() }) && self.phon.has_preset(cl)
    }

    /// main.rs prep: tokens -> PhonemeNet, maps, F0Net, decoder_f0e, TuneGRU, the decoder's input map.
    /// Err(frames) when the line is longer than the chains.
    pub fn prep(&mut self, tok: &[u16], cl: usize) -> Result<Prepped, usize> {
        assert!(tok.len() <= phon::MAX_TOK);
        let mut dur = vec![0u32; tok.len()];
        self.timing.start();
        let feats = self.phon.run(tok, cl, &mut dur);
        let (mut nf, mut ph) = (vec![0u32; phon::MAX_TOK], vec![0u16; 4 * MAX_T]); // room for a too-long line: Err below
        let td = maps::frames(&dur, SR, HOP, &mut nf, &mut ph);
        if td > MAX_T {
            return Err(td);
        }
        let t = td;
        self.timing.lap(0);
        let mut pos = vec![0.0f32; maps::POS_CH * t];
        maps::pos_channels(tok, &nf[..tok.len()], &ph, t, &mut pos);
        let feat = |c: usize, k: usize| feats[c * phon::LP + ph[k] as usize + 1];
        // full_student.Melody: a row per segment (word or separator), its level code, 3 channels per frame (lv[c][t]),
        // for either backend (the KPU F0Net chains carry the level channels too since tts_export --full --level)
        let lv: Option<Vec<f32>> = match self.melody.as_ref().filter(|m| self.use_melody && m.s_frame(cl).is_some()) {
            None => None,
            Some(m) => {
                let sf = m.s_frame(cl).unwrap();
                let sep = |k: usize| (1..=16).contains(&tok[k]);
                let mut segs = vec![];
                let mut i = 0;
                while i < tok.len() {
                    if sep(i) {
                        segs.push((i, i + 1, false));
                        i += 1;
                        continue;
                    }
                    let mut j = i;
                    while j < tok.len() && !sep(j) {
                        j += 1;
                    }
                    segs.push((i, j, true));
                    i = j;
                }
                let mut rows = vec![];
                for &(a, b, w) in &segs {
                    for c in 0..phon::DIM {
                        rows.push((a..b).map(|k| feats[c * phon::LP + k + 1]).sum::<f32>() / (b - a) as f32);
                    }
                    rows.extend_from_slice(sf);
                    let n: u32 = nf[a..b].iter().sum();
                    rows.push(libm::logf(n.max(1) as f32) / 3.0);
                    rows.push(if w { 1.0 } else { 0.0 });
                }
                let mut rng = melody::LineRng::from_tokens(tok.iter().map(|&t| t as u32));
                self.timing.lap(0);
                let codes = m.codes_sampled(&rows, self.melody_temp, &mut rng);
                self.timing.lap(1);
                let mut tc = vec![0usize; tok.len()];
                for (&(a, b, w), &c) in segs.iter().zip(&codes) {
                    tc[a..b].fill(if w { c } else { 0 });
                }
                let mut lv = vec![0.0f32; 3 * t];
                for k in 0..t {
                    let c = tc[ph[k] as usize];
                    let word = (c >= m.first) as u32 as f32;
                    lv[k] = m.gain * (((c as f32 - m.first as f32) * m.bin - m.range) / 600.0 * word);
                    lv[t + k] = m.gain * word;
                    lv[2 * t + k] = m.gain * (c == 0) as u32 as f32;
                }
                Some(lv)
            }
        };
        let level = lv.is_some() && self.wf0l[cl].is_some();
        if let (Some(wf), Some(wd)) = (if level { self.wf0l[cl].as_ref() } else { self.wf0[cl].as_ref() }, self.wdec.as_ref()) {
            // native: F0Net on [features, position (, word levels)] frames, decoder_f0e, TuneGRU on the features as the
            // decoder input's u8 codes (what it trained on), then the decoder on [features, tuned F0 input]
            let ci = wf.c_in;
            let mut x = vec![0.0f32; t * ci];
            for k in 0..t {
                for c in 0..phon::DIM {
                    x[k * ci + c] = feat(c, k);
                }
                for c in 0..maps::POS_CH {
                    x[k * ci + phon::DIM + c] = pos[c * t + k];
                }
            }
            if level {
                let lv = lv.as_ref().unwrap();
                let o = phon::DIM + maps::POS_CH;
                for k in 0..t {
                    for c in 0..3 {
                        x[k * ci + o + c] = lv[c * t + k];
                    }
                }
            }
            let name = format!("WF0{}{cl}.BIN", if level { 'L' } else { 'P' });
            let y = self.accel.as_ref().and_then(|a| a.run(&name, &x, t)).unwrap_or_else(|| wf.run(&x, t));
            self.timing.lap(2);
            let mut raw = vec![0.0f32; 3 * t];
            for k in 0..t {
                for c in 0..3 {
                    raw[c * t + k] = y[k * 3 + c];
                }
            }
            let mut f0e = vec![0.0f32; 3 * t];
            pitch::decoder_f0e(&raw, t, 0.0, 0.0, &mut f0e);
            self.raw = raw;
            let (dec_ins, iq_scale, iq_zp) = (&self.dec_ins, self.iq_scale, self.iq_zp);
            let codes = &mut self.codes;
            codes.clear();
            self.tune.tune(|i, out| {
                for (c, v) in out.iter_mut().enumerate() {
                    *v = pitch::quant_in(feat(c, i), dec_ins[c], iq_scale, iq_zp);
                }
                codes.extend_from_slice(out);
            }, &mut f0e, t);
            self.timing.lap(3);
            let di = wd.c_in;
            let mut xd = vec![0.0f32; t * di];
            for k in 0..t {
                for c in 0..phon::DIM {
                    xd[k * di + c] = feat(c, k);
                }
                for c in 0..3 {
                    xd[k * di + phon::DIM + c] = f0e[c * t + k];
                }
            }
            let dec = self.accel.as_ref().and_then(|a| a.run("WDEC.BIN", &xd, t)).unwrap_or_else(|| wd.run(&xd, t));
            self.timing.lap(4);
            return Ok(Prepped { t, h: 0, f0e, tok: tok.to_vec(), dur, dec: Some(dec) });
        }
        // the KPU chains (board parity): folded maps of at most their compiled height
        let f0n = self.f0nets[cl].as_ref().expect("no F0Net for the preset");
        let (wid, halo) = (self.dec.w, self.halo);
        let (h_f0, h) = (maps::fold_rows(td, f0n.chain.w, f0n.halo), maps::fold_rows(td, wid, halo));
        if h_f0 > f0n.chain.h_max || h > self.dec.h_max {
            return Err(td);
        }
        // a level-conditioned chain (c_in = features + position + 3) reads the melody's channels, as ttsrun's prep does
        let lo = phon::DIM + maps::POS_CH;
        let extra = f0n.chain.c_in.saturating_sub(lo);
        let lvk = if extra > 0 {
            assert!(extra == 3 && lv.is_some(), "F0P{cl}.KPN has {extra} word-level input channels: MELO.BIN (web_export --lm) and use_melody are needed");
            lv.as_deref()
        } else {
            None
        };
        maps::fill(kpu::line_ptr(f0n.chain.src), f0n.chain.c_in, h_f0, f0n.chain.w, f0n.halo, t,
                   |c, k| if c < phon::DIM { feat(c, k) } else if c < lo { pos[(c - phon::DIM) * t + k] } else { lvk.unwrap()[(c - lo) * t + k] },
                   &f0n.in_scale, f0n.iq_scale, f0n.iq_zp);
        self.f0_map = unsafe { core::slice::from_raw_parts(kpu::line_ptr(f0n.chain.src), kpu::map_lines(f0n.chain.c_in, h_f0, f0n.chain.w) * 64) }.to_vec();
        if let Some(m) = self.f0_map_override.take() {
            unsafe { core::ptr::copy_nonoverlapping(m.as_ptr(), kpu::line_ptr(f0n.chain.src), m.len()) };
        }
        f0n.chain.run(h_f0, &mut self.scratch);
        let mut raw = vec![0.0f32; 3 * t];
        let mut f0e = vec![0.0f32; 3 * t];
        f0n.read(h_f0, t, &mut raw);
        pitch::decoder_f0e(&raw, t, 0.0, 0.0, &mut f0e);
        let c_in = self.dec.c_in;
        maps::fill(kpu::line_ptr(self.dec.src), c_in, h, wid, halo, t, |c, k| if c < phon::DIM { feat(c, k) } else { 0.0 },
                   &self.dec_ins, self.iq_scale, self.iq_zp);
        let s = wid - 2 * halo;
        let base = kpu::line_ptr(self.dec.src);
        let codes = &mut self.codes;
        codes.clear();
        self.tune.tune(|i, out| {
            // frame i at row i / s, except the line's last frames, which only the last row's halo columns hold
            // (ttsrun reads row i / s there: past the map)
            let row = (i / s).min(h - 1);
            for (c, v) in out.iter_mut().enumerate() {
                *v = unsafe { *base.add(kpu::offset(c, row, i - row * s, h, wid)) };
            }
            codes.extend_from_slice(out);
        }, &mut f0e, t);
        for c in 0..3 {
            for row in 0..h {
                for col in 0..wid.min(t.saturating_sub(row * s)) {
                    let v = pitch::quant_in(f0e[c * t + row * s + col], self.in_f0[c], self.iq_scale, self.iq_zp);
                    unsafe { *base.add(kpu::offset(c_in - 3 + c, row, col, h, wid)) = v };
                }
            }
        }
        Ok(Prepped { t, h, f0e, tok: tok.to_vec(), dur, dec: None })
    }

    /// The decoder on the prepared map, then main.rs render_line (one thread): int16 samples, (t - 1) * HOP of them.
    pub fn render(&mut self, p: &Prepped) -> Vec<i16> {
        let mut out = Vec::new();
        self.render_into(p, &mut |c| out.extend_from_slice(c));
        out
    }

    /// render, handing out the samples as they become final (after each block of FB head frames), so a player can
    /// start before the line is done. The same samples as render, in order.
    pub fn render_into(&mut self, p: &Prepped, emit: &mut dyn FnMut(&[i16])) {
        let t_dec = p.t;
        let t2 = 2 * (t_dec - 1) + 1;
        let (h2, len) = (HOP / 2, (t_dec - 1) * HOP);
        // decoder output frames: the native net's, or the KPU chain's out of the AI SRAM, dequantized (DecOut.frame)
        let dec = match &p.dec {
            Some(d) => d.clone(),
            None => {
                self.dec.run(p.h, &mut self.scratch);
                let (wid, halo) = (self.dec.w, self.halo);
                let s = wid - 2 * halo;
                let ob = kpu::line_ptr(self.dec.dst);
                let mut dec = vec![0.0f32; t_dec * CH];
                for i in 0..t_dec {
                    let row = (if i < s + halo { 0 } else { (i - halo) / s }).min(p.h - 1);
                    let col = i - row * s;
                    for c in 0..CH {
                        let q = unsafe { *ob.add(kpu::offset(c, row, col, p.h, wid)) } as f32;
                        dec[i * CH + c] = ((q - self.zp) * self.inv_scale) * self.inv_out[c];
                    }
                }
                dec
            }
        };
        let up = |x: &dyn Fn(usize) -> f32, t: usize| -> f32 {
            let i0 = (t / 2).min(t_dec - 2);
            let a = if t / 2 > t_dec - 2 { 1.0 } else if t % 2 == 1 { 0.5 } else { 0.0 };
            (1.0 - a) * x(i0) + a * x(i0 + 1)
        };
        // source_frames + the harmonic source for the whole line
        let f0f: Vec<f64> = (0..t2).map(|t| libm::exp(up(&|i| p.f0e[i], t) as f64).max(50.0)).collect();
        let vf: Vec<f64> = (0..t2).map(|t| 1.0 / (1.0 + libm::exp(-(up(&|i| p.f0e[t_dec + i], t) as f64)))).collect();
        let mut src = vec![0.0f32; len];
        let two_pi = 2.0 * core::f64::consts::PI;
        let (inv_h2, k_num, w_per_hz) = (1.0 / h2 as f64, 0.95 * SR as f64 / 2.0, two_pi / SR as f64);
        let mut cum = 0.0f64;
        for (n, sv) in src.iter_mut().enumerate() {
            let i0 = (n / h2).min(t2 - 2);
            let a = n as f64 * inv_h2 - i0 as f64;
            let f0 = (1.0 - a) * f0f[i0] + a * f0f[i0 + 1];
            let v = (1.0 - a) * vf[i0] + a * vf[i0 + 1];
            cum += w_per_hz * f0;
            let phi = cum - two_pi * libm::floor(cum / two_pi);
            let k = libm::floor(k_num / f0).max(1.0);
            let den = sin_f64(phi * 0.5);
            let e = if den.abs() > 1e-6 { sin_f64(k * phi * 0.5) * sin_f64((k + 1.0) * phi * 0.5) / den } else { 0.0 };
            *sv = (e * v) as f32;
        }
        let src_at = |j: isize| -> f32 {
            let j = if j < 0 { -j } else if j >= len as isize { 2 * (len as isize - 1) - j } else { j } as usize;
            src[j]
        };
        // head inputs per head frame: up-sampled, depthwise 3-tap (zero padded), then the int8 projection, 8 frames at a time
        let mut acc = vec![0.0f32; len + NFFT + h2 * FB];
        let mut hd = vec![[0.0f32; FB]; OUT];
        let mut xt = vec![[0.0f32; FB]; CH];
        let mut zt = vec![[0.0f32; FB]; self.hdown.as_ref().map_or(0, |h| h.2)];
        let mut u = vec![[0.0f32; CH]; FB + 2];
        // normalize by the summed squared window (exact at the edges), drop the HALF padding
        let fin = |acc: &[f32], p: usize| -> i16 {
            let tlo = if p + 1 > NFFT { (p + 1 - NFFT + h2 - 1) / h2 } else { 0 };
            let thi = (p / h2).min(t2 - 1);
            let mut env = 0.0f32;
            for t in tlo..=thi {
                let w = self.win[p - t * h2];
                env += w * w;
            }
            let a = acc[p];
            let y = if env > 1e-11 { a / env } else { a };
            roundf(y.clamp(-1.0, 1.0) * 32767.0) as i16
        };
        let mut done = HALF; // acc[HALF..done] handed out
        let mut chunk: Vec<i16> = Vec::with_capacity(FB * h2);
        let mut t0 = 0;
        while t0 < t2 {
            let nf = FB.min(t2 - t0);
            for k in 0..FB + 2 {
                let t = t0 as isize - 1 + k as isize;
                for c in 0..CH {
                    u[k][c] = if t >= 0 && (t as usize) < t2 { up(&|i| dec[i * CH + c], t as usize) } else { 0.0 };
                }
            }
            for f in 0..FB {
                for c in 0..CH {
                    xt[c][f] = if f < nf { u[f][c] * self.dw[c * 3] + u[f + 1][c] * self.dw[c * 3 + 1] + u[f + 2][c] * self.dw[c * 3 + 2] + self.dwb[c] } else { 0.0 };
                }
            }
            // low-rank head: its first factor (row-scaled, no bias) into zt, which the projection then reads
            let (px, pk) = match &self.hdown {
                Some((dq, ds, rank)) => {
                    for o in (0..*rank).step_by(2) {
                        let (mut a, mut b) = ([0.0f32; 8], [0.0f32; 8]);
                        pitch::dot2x8_i8(xt.as_ptr() as *const f32, 32, dq[o * CH..].as_ptr(), dq[(o + 1) * CH..].as_ptr(), 1, CH, &mut a, &mut b);
                        zt[o] = core::array::from_fn(|f| a[f] * ds[o]);
                        zt[o + 1] = core::array::from_fn(|f| b[f] * ds[o + 1]);
                    }
                    (zt.as_ptr(), *rank)
                }
                None => (xt.as_ptr(), CH),
            };
            for o in (0..OUT).step_by(2) {
                let (mut a, mut b) = ([0.0f32; 8], [0.0f32; 8]);
                pitch::dot2x8_i8(px as *const f32, 32, self.hq[o * pk..].as_ptr(), self.hq[(o + 1) * pk..].as_ptr(), 1, pk, &mut a, &mut b);
                let (s0, s1, c0, c1) = (self.hs[o], self.hs[o + 1], self.hb[o], self.hb[o + 1]);
                hd[o] = core::array::from_fn(|f| a[f] * s0 + c0);
                hd[o + 1] = core::array::from_fn(|f| b[f] * s1 + c1);
            }
            for f in 0..nf {
                let t = t0 + f;
                let mut x = [0.0f32; NFFT];
                let base = (t * h2) as isize - HALF as isize;
                for (k, v) in x.iter_mut().enumerate() {
                    *v = src_at(base + k as isize) * self.win[k];
                }
                let (mut sr, mut si) = ([0.0f32; BINS], [0.0f32; BINS]);
                self.fft.rfft(&x, &mut sr, &mut si);
                let (mut yr, mut yi) = ([0.0f32; BINS], [0.0f32; BINS]);
                for b in 0..BINS {
                    let m = exp_fast(hd[b][f].min(8.0));
                    let (cr, ci) = (hd[BINS + b][f], hd[2 * BINS + b][f]);
                    let nrm = fsqrt(cr * cr + ci * ci).max(1e-6);
                    let a = 1.0 / (1.0 + exp_fast(-hd[3 * BINS + b][f]));
                    let mag = fsqrt(sr[b] * sr[b] + si[b] * si[b]);
                    let hh = ((1.0 - a) * (mag / (mag + 1.0))).clamp(1e-4, 1.0 - 1e-4);
                    let (sh, sn) = (fsqrt(hh), fsqrt(1.0 - hh));
                    let inv = 1.0 / mag.max(1e-6);
                    let (pr, pi) = (sr[b] * inv, si[b] * inv);
                    let (rr, ri) = (cr / nrm, ci / nrm);
                    let (hr, hi) = (rr * pr - ri * pi, rr * pi + ri * pr);
                    let (us, uc) = sincos_fast(noise_phase((t * BINS + b) as u32));
                    yr[b] = m * (sh * hr + sn * uc);
                    yi[b] = m * (sh * hi + sn * us);
                }
                let mut yb = [0.0f32; NFFT];
                self.fft.irfft(&yr, &yi, &mut yb);
                for n in 0..NFFT {
                    acc[t * h2 + n] += yb[n] * self.win[n];
                }
            }
            t0 += FB;
            // frames >= t0 add only at acc[t0 * h2..]: everything before is final
            let upto = if t0 >= t2 { HALF + len } else { (t0 * h2).min(HALF + len) };
            if upto > done {
                chunk.clear();
                chunk.extend((done..upto).map(|p| fin(&acc, p)));
                emit(&chunk);
                done = upto;
            }
        }
    }
}

// ---- streaming text (main.rs stream_piece), with the G2P ----
#[cfg(feature = "g2p")]
pub struct Stream {
    text: Vec<u8>,
    off: usize,
    pub last: (usize, usize), // the spoken piece: [off, off + len) in text
}

#[cfg(feature = "g2p")]
impl Stream {
    pub fn new(text: &[u8]) -> Stream {
        Stream { text: text.to_vec(), off: 0, last: (0, 0) }
    }

    /// The next piece prepared, or None when the text is spoken.
    pub fn next(&mut self, eng: &mut Engine, cl: usize) -> Option<Prepped> {
        let mut tok = [0u16; phon::MAX_TOK];
        let mut max_tok = STREAM_TOK;
        let end = self.text.len();
        loop {
            let off = self.off;
            if off >= end {
                return None;
            }
            let raw = &self.text[off..end];
            let mut n = raw.len();
            let nt = loop {
                match g2p::normalize(&raw[..n]).and_then(|sp| g2p::text(sp, &mut tok[..max_tok])) {
                    Some((k, _)) => break Some(k),
                    None => match g2p::split(&raw[..n]) {
                        Some(k) if k < n => n = k,
                        _ => break None,
                    },
                }
            };
            let mut next = off + n;
            while next < end && self.text[next] == b' ' {
                next += 1;
            }
            let Some(nt) = nt else {
                self.off = next;
                continue;
            };
            match eng.prep(&tok[..nt], cl) {
                Ok(p) => {
                    self.off = next;
                    self.last = (off, n);
                    return Some(p);
                }
                Err(td) => max_tok = (nt * MAX_FRAMES / td).min(nt - 1).max(2),
            }
        }
    }

    pub fn last_text(&self) -> &[u8] {
        g2p::display(&self.text[self.last.0..self.last.0 + self.last.1])
    }
}

// ---- the browser API (plain exports; the page's worker copies the card files in, then pulls pieces) ----
#[cfg(feature = "g2p")]
mod api {
    use super::*;
    use std::collections::HashMap;

    #[cfg(webtts_voice)]
    static EMBED: &[u8] = include_bytes!(env!("WEBTTS_VOICE"));
    #[cfg(not(webtts_voice))]
    static EMBED: &[u8] = &[];

    struct State {
        files: HashMap<String, &'static [u8]>,
        eng: Option<Engine>,
        stream: Option<Stream>,
        pcm: Vec<i16>,
        text_out: Vec<u8>,
        times: Vec<u32>,
    }
    static mut ST: Option<State> = None;
    fn st() -> &'static mut State {
        unsafe {
            (*core::ptr::addr_of_mut!(ST)).get_or_insert_with(|| State { files: HashMap::new(), eng: None, stream: None, pcm: vec![], text_out: vec![], times: vec![] })
        }
    }

    #[no_mangle]
    pub extern "C" fn wt_alloc(n: usize) -> *mut u8 {
        let mut v = vec![0u8; n];
        let p = v.as_mut_ptr();
        core::mem::forget(v);
        p
    }

    /// A card file from the page: name (UTF-8) and bytes, both in buffers from wt_alloc.
    #[no_mangle]
    pub extern "C" fn wt_file(name: *const u8, name_len: usize, data: *const u8, len: usize) {
        let name = unsafe { core::str::from_utf8(core::slice::from_raw_parts(name, name_len)).unwrap().to_string() };
        let data = leak(unsafe { core::slice::from_raw_parts(data, len) });
        st().files.insert(name, data);
    }

    /// The voice compiled in (WEBTTS_VOICE at build time: a 'WTB1' bundle of the card files), when present: the files
    /// it holds, registered as wt_file would. Returns their count (0: none compiled in).
    #[no_mangle]
    pub extern "C" fn wt_embedded() -> usize {
        let Some(b) = option_env!("WEBTTS_VOICE").map(|_| EMBED) else { return 0 };
        assert_eq!(&b[..4], b"WTB1");
        let n = u32_at(b, 4);
        let mut o = 8;
        for _ in 0..n {
            let nl = u32_at(b, o);
            let name = core::str::from_utf8(&b[o + 4..o + 4 + nl]).unwrap().to_string();
            o += 4 + nl;
            let sz = u32_at(b, o);
            st().files.insert(name, leak(&b[o + 4..o + 4 + sz]));
            o = (o + 4 + sz).div_ceil(8) * 8;
        }
        n
    }

    /// After the files: the G2P and the models. Returns the G2P heap use in bytes.
    #[no_mangle]
    pub extern "C" fn wt_init() -> usize {
        let s = st();
        let mut scratch = vec![0u8; 64 << 10];
        let heap = g2p::init(s.files.get("G2P.BIN").expect("G2P.BIN"), &mut scratch);
        let files = &s.files;
        s.eng = Some(Engine::new(&|n| files.get(n).copied()));
        heap
    }

    /// The word melody model on (1) or off (0); returns whether this build has it.
    #[no_mangle]
    pub extern "C" fn wt_melody(on: i32) -> i32 {
        st().eng.as_mut().map_or(0, |e| {
            e.use_melody = on != 0;
            e.melody.is_some() as i32
        })
    }

    /// Word-level sampling temperature for the melody (0 = greedy, the reader before 2026-11-11).
    #[no_mangle]
    pub extern "C" fn wt_melody_temp(t: f32) {
        if let Some(e) = st().eng.as_mut() {
            e.melody_temp = t.max(0.0);
        }
    }

    #[no_mangle]
    pub extern "C" fn wt_has_preset(cl: usize) -> i32 {
        st().eng.as_ref().map_or(0, |e| e.has_preset(cl) as i32)
    }

    /// Text to speak (one sentence or paragraph; UTF-8).
    #[no_mangle]
    pub extern "C" fn wt_text(p: *const u8, n: usize) {
        st().stream = Some(Stream::new(unsafe { core::slice::from_raw_parts(p, n) }));
    }

    /// Renders the next piece of the text in preset `cl`: its sample count (0: the text is spoken). Samples at wt_pcm,
    /// the piece's display text at wt_piece.
    #[no_mangle]
    pub extern "C" fn wt_next(cl: usize) -> usize {
        let s = st();
        let (Some(eng), Some(stream)) = (s.eng.as_mut(), s.stream.as_mut()) else { return 0 };
        match stream.next(eng, cl) {
            None => 0,
            Some(p) => {
                s.pcm = eng.render(&p);
                s.text_out = stream.last_text().to_vec();
                // when each display character appears (ms from the piece's start), as the K210 screen types it
                s.times = vec![0; s.text_out.len()];
                reveal::schedule(&s.text_out, &p.tok, &p.dur, &mut s.times);
                s.pcm.len()
            }
        }
    }

    #[no_mangle]
    pub extern "C" fn wt_pcm() -> *const i16 {
        st().pcm.as_ptr()
    }

    #[no_mangle]
    pub extern "C" fn wt_piece() -> *const u8 {
        st().text_out.as_ptr()
    }

    /// ui reveal.rs's schedule for the piece's display text: u32 ms per byte
    #[no_mangle]
    pub extern "C" fn wt_times() -> *const u32 {
        st().times.as_ptr()
    }

    #[no_mangle]
    pub extern "C" fn wt_piece_len() -> usize {
        st().text_out.len()
    }
}
