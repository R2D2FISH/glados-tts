//! The TTS student on the board, G2P and pitch path included: glados-tts tools/k210/tts_export.py --full writes /TTS on
//! the SD card (the G2P's G2P.BIN, F0Net per preset F0Pc.KPN + F0Qc.BIN, TuneGRU TUNEG.BIN, PhonemeNet PHONW.BIN, the
//! KPU decoder chain DEC.KPN with DECQ.BIN, the int8 head HEAD8.BIN, and test lines LINEn.BIN 'LIN4': phoneme tokens +
//! preset, F0Net's input map and the decoder's input map without its F0 channels, with TEXTn.TXT, the line's normalized
//! text). Per line: the G2P (../g2p: espeak-ng's core + the frontend, C) turns TEXTn.TXT into tokens, checked against
//! LINEn.BIN's (which drive the rest, as the host's maps were built from them); PhonemeNet runs (phon.rs, CPU; features and
//! durations also to /TTS/PHONn.BIN), the device builds F0Net's and the decoder's input maps from it (maps.rs; the
//! host's copies in LINEn.BIN only check them), F0Net runs on the KPU (its preset's chain, loaded when the preset changes), its raw contour is read
//! out of the AI SRAM, the decoder's input map is built, and decoder_f0e and TuneGRU (pitch.rs, CPU, reading the map's
//! PhonemeNet codes) make the decoder's F0 input, whose codes go into the map; the 33-layer decoder runs on the KPU and leaves its output
//! there; the head reads decoder frames out of the AI SRAM as it goes (dequantized, a few cached), up-samples x2,
//! projects (int8 weights, both harts, hand-scheduled asm), and per frame does the source STFT, HN glue with hashed
//! noise phases (lowbias32 of frame * 257 + bin, the same as tts_export.noise_phases), irfft and overlap-add (both
//! harts). The harmonic source is generated a chunk ahead into a ring and the overlap-add ring releases finished
//! samples, played on the speaker as they come (audio.rs: a ring + DMA interrupts, gain from /TTS/GAIN.TXT in dB,
//! default -30) or with SAVE_OUT streamed to /TTS/OUTn.RAW instead, so memory doesn't grow with the line. /TTS/F0En.BIN gets each line's pitch
//! stages (f32 raw, decoder_f0e, tuned; [3, T] each). `tts_export.py --compare` checks both against the host reference
//! (int8 KPU simulation + pitch_ref.py + head_ref.py); pitchsim checks pitch.rs on QEMU. Build for the lp64f target
//! (README): the K210 FPU doesn't NaN-box.
#![no_std]
#![no_main]

use core::sync::atomic::{AtomicU32, Ordering};
use embedded_sdmmc::{Mode, VolumeIdx};
use k210::{kpu, print, println, sysctl};
use k210_rt as _;

mod audio;
mod maps;
mod melody;
mod phon;
mod screen;
mod pitch;

const NFFT: usize = 512;
const HALF: usize = NFFT / 2;
const BINS: usize = 257;
const CH: usize = 384;
const OUT: usize = 4 * BINS;
const SPLIT: usize = OUT / 2 / 2 * 2; // hart 0 rows 0..SPLIT, hart 1 SPLIT..OUT (even counts)
const FB: usize = 8; // head frames per chunk (projection pass)
const SD_DIR: &str = "TTS";
const MAX_T: usize = 2100; // decoder frames per line (~22 s)
const MAX_TD: usize = 900; // frames a line can actually have: the decoder's compiled 9 rows
const MAX_T2: usize = 2 * MAX_TD;
const MAX_LAYERS: usize = 64;
const SRC_RING: usize = 4096; // harmonic source samples kept (a chunk needs (FB - 1) * h2 + NFFT)
const ACC_N: usize = FB * 128 + NFFT; // overlap-add window: one chunk of frames
const PCM_BUF: usize = 2048; // samples per SD write (check mode; the speaker gets every chunk)
const SAVE_OUT: bool = false; // write /TTS/OUTn.RAW (for tts_export --compare) instead of playing
const GAIN_DB: i32 = -30;
const HOP: usize = 256; // streamed lines (LINEn.BIN's own otherwise, checked equal)
const SR: usize = 24_000;
const MAX_FRAMES: usize = 880; // a little under the decoder's 9 rows (tts_export --max-frames 896)
const STREAM_PRESET: usize = 0; // the voice she starts in, by cluster: 0 sarcasm, 1 deadpan, 2 announcer (the Portal 1 one), 4 taunt, 5 rant
const CAPTURE_PRESET: usize = 2; // what cap_compare.py renders (and no glitches, so a capture stays comparable)
const VOICES: [usize; 5] = [0, 1, 2, 4, 5];
const GLITCH_EVERY: u32 = 6; // about one sentence in this many ends in a glitch: 0 = never
const STATIC_SAMPLES: usize = 7200; // 300 ms: the static over a voice change
const STATIC_AMP: f32 = 4000.0;
const GLIDE_FRAMES: usize = 15; // 160 ms: the voice comes back from below its pitch ("warming up")
const OVERLAP: bool = true; // debug: false = hart 0 waits for each prep before rendering (no overlap)
const SPEAKER: bool = true; // debug: false = no I2S, no DMA interrupt
const TRACE: bool = false; // debug: a line of checksums per piece, one per stage (which stage differs between runs?)
const NOISE_SEED: u32 = 0x9E37_79B9;
const FUSE_BELOW: usize = 40; // chars: a shorter sentence is joined to the next (cap_compare.py keeps the same rule)
const FUSE_MAX: usize = 130; // chars of a fused piece: about STREAM_TOK's tokens
const N_PRESETS: usize = 8; // F0Pc.KPN, c < 8

#[repr(C, align(256))]
struct Bytes<const N: usize>([u8; N]);
static mut BLOB: Bytes<{ 2544 << 10 }> = Bytes([0; 2544 << 10]); // the decoder chain's blob (2544 KB now), read here via the uncached alias; G2P.BIN staged here at boot
static mut F0BLOB: Bytes<{ 108 << 10 }> = Bytes([0; 108 << 10]); // the current preset's F0Net blob (uncached alias)
static mut WTS: Bytes<{ 1156 << 10 }> = Bytes([0; 1156 << 10]); // HEAD8.BIN, TUNEG.BIN, PHONW.BIN (1554.75 KB now)
static mut TOK: [u16; phon::MAX_TOK] = [0; phon::MAX_TOK];
static mut DUR: [u32; phon::MAX_TOK] = [0; phon::MAX_TOK];
static mut NF: [u32; phon::MAX_TOK] = [0; phon::MAX_TOK]; // frames per token
static mut PH: [u16; MAX_T] = [0; MAX_T]; // each frame's token
static mut POS: [f32; maps::POS_CH * MAX_TD] = [0.0; maps::POS_CH * MAX_TD]; // F0Net's position channels
static mut DEC_INS: [f32; 256] = [0.0; 256]; // the decoder input map's in_scale
static mut SMALL: Bytes<{ 12 << 10 }> = Bytes([0; 12 << 10]); // headers, DECQ, layer words, map checks below 8K; text (G2P MAX_TEXT) above
static mut SRC: [f32; SRC_RING] = [0.0; SRC_RING];
static mut ACC: [f32; ACC_N] = [0.0; ACC_N];
static mut PCM: [i16; PCM_BUF] = [0; PCM_BUF];
static mut XT: [[f32; FB]; CH] = [[0.0; FB]; CH]; // the chunk's head inputs, interleaved by frame
static mut ZT: [[f32; FB]; RANK] = [[0.0; FB]; RANK]; // the chunk through the head's first factor
static mut HD: [[f32; FB]; OUT] = [[0.0; FB]; OUT]; // projection outputs
static mut YB: [[f32; NFFT]; FB] = [[0.0; NFFT]; FB]; // the chunk's windowed irfft frames
static mut F0F: [f64; MAX_T2] = [0.0; MAX_T2]; // per head frame: max(exp(log F0), 50)
static mut VF: [f64; MAX_T2] = [0.0; MAX_T2]; // per head frame: sigmoid(voicing logit)
static mut F0E: [f32; 3 * MAX_TD] = [0.0; 3 * MAX_TD]; // the decoder's F0 input (TuneGRU's output)
static mut RAW: [f32; 3 * MAX_TD] = [0.0; 3 * MAX_TD]; // F0Net's output
static mut QC: [u8; 3 * MAX_TD] = [0; 3 * MAX_TD]; // F0E's codes in the decoder's input map
static mut F0NETS: [Option<F0Net>; N_PRESETS] = [const { None }; N_PRESETS];
static mut UP: [[f32; CH]; FB + 2] = [[0.0; CH]; FB + 2]; // 15 KB: off the 64 KB stack
static mut DEC_CACHE: [[f32; CH]; 8] = [[0.0; CH]; 8]; // dequantized decoder frames (DecOut)

fn f32s(b: &[u8], off: usize, n: usize) -> &[f32] {
    assert!(off % 4 == 0 && off + 4 * n <= b.len());
    unsafe { core::slice::from_raw_parts(b.as_ptr().add(off) as *const f32, n) }
}
fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}

// ---- fast maths ----
#[inline(always)]
fn fsqrt(x: f32) -> f32 {
    let r: f32;
    unsafe { core::arch::asm!("fsqrt.s {0}, {1}", out(freg) r, in(freg) x, options(pure, nomem, nostack)) };
    r
}

#[inline(always)]
fn roundf(x: f32) -> f32 {
    libm::floorf(x + 0.5)
}

/// e^x, |rel err| ~1e-7 over the clamp range [-87, 88].
#[inline(always)]
fn exp_fast(x: f32) -> f32 {
    let x = x.clamp(-87.0, 88.0);
    let n = roundf(x * core::f32::consts::LOG2_E);
    let f = x - n * 0.693_145_75 - n * 1.428_606_8e-6;
    let p = 1.0 + f * (1.0 + f * (0.5 + f * (1.0 / 6.0 + f * (1.0 / 24.0 + f * (1.0 / 120.0 + f * (1.0 / 720.0))))));
    p * f32::from_bits((((n as i32) + 127) as u32) << 23)
}

/// (sin x, cos x) for moderate |x| (the noise phases, [0, 2 pi)): quadrant reduction, |err| ~1e-7.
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

/// sin x in f64 for |x| up to ~1e4 (the harmonic source's K phi / 2): Cody-Waite quadrant reduction, Taylor to x^15.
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

// ---- head projection, int8 weights (HEAD8.BIN: one scale per output row), pitch::dot2x8_i8 ----
const RANK: usize = 96; // the head's projection is factored: 384 -> RANK -> 1028
struct Weights {
    dq: &'static [i8], // [RANK][CH]
    ds: &'static [f32], // [RANK] row scales
    q: &'static [i8],  // [OUT][RANK]
    s: &'static [f32], // [OUT] row scales
    b: &'static [f32], // [OUT]
}
static mut WEIGHTS: Option<Weights> = None;

/// The head's first factor: XT -> ZT, rows o0..o1
#[inline(never)]
fn down_rows(o0: usize, o1: usize) {
    let wt = unsafe { (*core::ptr::addr_of!(WEIGHTS)).as_ref().unwrap() };
    let xt = unsafe { &*core::ptr::addr_of!(XT) };
    let out = unsafe { &mut *core::ptr::addr_of_mut!(ZT) };
    let mut o = o0;
    while o < o1 {
        let (mut a, mut b) = ([0.0f32; 8], [0.0f32; 8]);
        pitch::dot2x8_i8(xt.as_ptr() as *const f32, 32, wt.dq[o * CH..].as_ptr(), wt.dq[(o + 1) * CH..].as_ptr(), 1, CH, &mut a, &mut b);
        let (s0, s1) = (wt.ds[o], wt.ds[o + 1]);
        out[o] = core::array::from_fn(|f| a[f] * s0);
        out[o + 1] = core::array::from_fn(|f| b[f] * s1);
        o += 2;
    }
}

/// The second factor: ZT -> HD, rows o0..o1
#[inline(never)]
fn proj_rows(o0: usize, o1: usize) {
    let wt = unsafe { (*core::ptr::addr_of!(WEIGHTS)).as_ref().unwrap() };
    let xt = unsafe { &*core::ptr::addr_of!(ZT) };
    let out = unsafe { &mut *core::ptr::addr_of_mut!(HD) };
    let mut o = o0;
    while o < o1 {
        let (mut a, mut b) = ([0.0f32; 8], [0.0f32; 8]);
        pitch::dot2x8_i8(xt.as_ptr() as *const f32, 32, wt.q[o * RANK..].as_ptr(), wt.q[(o + 1) * RANK..].as_ptr(), 1, RANK, &mut a, &mut b);
        let (s0, s1, c0, c1) = (wt.s[o], wt.s[o + 1], wt.b[o], wt.b[o + 1]);
        out[o] = core::array::from_fn(|f| a[f] * s0 + c0);
        out[o + 1] = core::array::from_fn(|f| b[f] * s1 + c1);
        o += 2;
    }
}

// ---- real FFT pair (headbench, checked against a direct DFT on the board) ----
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


// ---- noise: counter-based, so either hart can draw any frame's phases ----
#[inline(always)]
fn noise_phase(i: u32) -> f32 {
    let mut h = i.wrapping_add(NOISE_SEED); // lowbias32
    h ^= h >> 16;
    h = h.wrapping_mul(0x7FEB_352D);
    h ^= h >> 15;
    h = h.wrapping_mul(0x846C_A68B);
    h ^= h >> 16;
    (h >> 8) as f32 * (core::f32::consts::TAU / 16_777_216.0)
}

// ---- per-frame work, shared by both harts: everything it reads is fixed for the chunk ----
struct Frames {
    fft: Fft,
    win: [f32; NFFT],
    len: usize, // source / output samples
    h2: usize,  // head hop
    t0: usize,  // chunk start (head frame)
    nf: usize,  // frames in the chunk
}
static mut FRAMES: Option<Frames> = None;

/// Source sample j of the line (reflect-padded at both ends), from the ring.
#[inline(always)]
fn src_at(src: &[f32; SRC_RING], j: isize, len: usize) -> f32 {
    let j = if j < 0 { -j } else if j >= len as isize { 2 * (len as isize - 1) - j } else { j } as usize;
    src[j % SRC_RING]
}

/// Head frame t0 + f of the chunk: source STFT, HN glue, irfft, window -> YB[f].
fn frame_work(fr: &Frames, f: usize) {
    let src = unsafe { &*core::ptr::addr_of!(SRC) };
    let hd = unsafe { &*core::ptr::addr_of!(HD) };
    let yb = unsafe { &mut (*core::ptr::addr_of_mut!(YB))[f] };
    let (t, len, h2, win) = (fr.t0 + f, fr.len, fr.h2, &fr.win);
    let mut x = [0.0f32; NFFT];
    let base = (t * h2) as isize - HALF as isize;
    for (k, v) in x.iter_mut().enumerate() {
        *v = src_at(src, base + k as isize, len) * win[k];
    }
    let (mut sr, mut si) = ([0.0f32; BINS], [0.0f32; BINS]);
    fr.fft.rfft(&x, &mut sr, &mut si);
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
    fr.fft.irfft(&yr, &yi, yb);
    for n in 0..NFFT {
        yb[n] *= win[n];
    }
}

/// This hart's share of the chunk: frames f = hart, hart + 2, ...
fn frames_for(hart: usize) {
    let fr = unsafe { (*core::ptr::addr_of!(FRAMES)).as_ref().unwrap() };
    let mut f = hart;
    while f < fr.nf {
        frame_work(fr, f);
        f += 2;
    }
}

// ---- hart 1: one job per GO ----
const JOB_PROJ: u32 = 1;
const JOB_FRAMES: u32 = 2;
const JOB_G2P: u32 = 3;
const JOB_PREP: u32 = 4;
const JOB_DOWN: u32 = 5;
static GO: AtomicU32 = AtomicU32::new(0);
static JOB: AtomicU32 = AtomicU32::new(0);
static DONE: AtomicU32 = AtomicU32::new(0);

fn hart1_where() {
    let pc: usize;
    unsafe { core::arch::asm!("csrr {0}, mepc", out(reg) pc) };
    k210::eprintln!("  hart 1 interrupted at {pc:#x}, prep stage {}", PREP_STAGE.load(Ordering::Relaxed));
}

fn hart1() -> ! {
    k210_rt::set_ipi_hook(hart1_where);
    unsafe { core::arch::asm!("csrs mstatus, {0}", in(reg) 8usize) }; // MIE: the watchdog's IPI asks where it is
    let mut seen = 0;
    loop {
        let g = GO.load(Ordering::Acquire);
        if g != seen {
            seen = g;
            match JOB.load(Ordering::Acquire) {
                JOB_DOWN => down_rows(RANK / 2, RANK),
                JOB_PROJ => proj_rows(SPLIT, OUT),
                JOB_FRAMES => frames_for(1),
                JOB_G2P => g2p_job(),
                JOB_PREP => prep_job(),
                _ => {}
            }
            DONE.store(g, Ordering::Release);
        }
    }
}

/// The G2P runs on hart 1: espeak's clause translation takes ~51 KB of stack (MakePhonemeList alone 40 KB), which
/// doesn't fit on hart 0's 64 KB under main()'s ~49 KB frame; hart 1's stack is otherwise shallow.
static mut G2P_JOB: (usize, usize, isize) = (0, 0, -1); // text, its length -> token count (-1: too long)
static mut G2P_TOK: [u16; phon::MAX_TOK] = [0; phon::MAX_TOK];

fn g2p_job() {
    unsafe {
        let job = &mut *core::ptr::addr_of_mut!(G2P_JOB);
        let text = core::slice::from_raw_parts(job.0 as *const u8, job.1);
        job.2 = g2p::text(text, &mut *core::ptr::addr_of_mut!(G2P_TOK)).map_or(-1, |(n, _)| n as isize);
    }
}

/// Normalized text -> tokens on hart 1 (hart 0 waits).
fn g2p_on_hart1(text: &[u8]) -> Option<&'static [u16]> {
    unsafe { *core::ptr::addr_of_mut!(G2P_JOB) = (text.as_ptr() as usize, text.len(), -1) };
    both_harts(JOB_G2P, || {});
    let n = unsafe { (*core::ptr::addr_of!(G2P_JOB)).2 };
    (n >= 0).then(|| unsafe { &(&*core::ptr::addr_of!(G2P_TOK))[..n as usize] })
}

/// Hart 1 has finished its last job (render splits work with it only then).
fn hart1_idle() -> bool {
    DONE.load(Ordering::Acquire) == GO.load(Ordering::Relaxed)
}

/// Give hart 1 a job without waiting (wait with `while !hart1_idle()`).
fn hart1_start(job: u32) {
    JOB.store(job, Ordering::Release);
    GO.store(GO.load(Ordering::Relaxed) + 1, Ordering::Release);
}

// ---- a line's preparation: everything before the decoder runs ----
// While line N renders (the CPU reading the decoder's output at lines 6912.. of the AI SRAM), hart 1 prepares N + 1:
// G2P, PhonemeNet, both input maps, F0Net (KPU; its activations stay below line 5184) and TuneGRU. Only the decoder
// itself (all of 0..13824) waits for line N to finish; it runs while the ring plays N's last 340 ms. Every buffer
// prep writes (TOK's G2P check, DUR, NF, PH, POS, RAW, F0E, QC, PhonemeNet's) is free once render_line has its source
// frames (source_frames, F0F / VF); SD stays on hart 0, which reads each line's inputs while hart 1 is idle.

/// LINEn.BIN's header
#[derive(Clone, Copy, Default)]
struct Hdr {
    t: usize,
    hop: usize,
    sr: usize,
    cl: usize,
    h_f0: usize,
    h: usize,
    f0_bytes: usize,
    map_bytes: usize,
    nt: usize,
}

/// What prep needs besides the line: the models and the decoder input map's layout
struct Ctx<'a> {
    phon: &'a phon::Phon,
    tune: &'a pitch::TuneG,
    f0nets: &'a [Option<F0Net>; N_PRESETS],
    dec_src: usize,
    c_in: usize,
    wid: usize,
    halo: usize,
    dec_ins: &'a [f32],
    iq_scale: f32,
    iq_zp: u32,
    in_f0: [f32; 3],
    dec_hmax: usize,
    melody: Option<&'a melody::Melody>,
}

/// Checks and dumps (check mode, hart 0): called as prep reaches each stage
enum Stage<'b> {
    Phon(&'b [f32], &'b [u32]), // features [DIM][LP], durations
    F0Map,
    F0e(&'b [f32], &'b [f32]), // F0Net's raw contour, decoder_f0e
    DecMap,
    Tuned(&'b [f32]),
}

#[derive(Default)]
struct Prepped {
    hdr: Hdr, // the line as prepared (streamed text: T and the fold rows from the device's own durations)
    text: (usize, usize), // streamed: the piece spoken, as (offset, length) in the pending text
    g2p_note: &'static str,
    cyc: Cyc, // g2p, phon, maps, f0net, pitch
    tune: u64,
    melody: u64,
    total: u64,
}

#[inline(never)]
fn g2p_here(text: &[u8]) -> Option<&'static [u16]> {
    let tok = unsafe { &mut *core::ptr::addr_of_mut!(G2P_TOK) };
    g2p::text(text, tok).map(|(n, _)| &tok[..n])
}

/// One hart at a time in the AI SRAM: a hart 1 store there while hart 0 reads the decoder's output hung hart 1 for
/// good (2026-10-28, maps::fill during render_line), so every CPU or KPU access while both harts run holds this.
static AI_LOCK: core::sync::atomic::AtomicBool = core::sync::atomic::AtomicBool::new(false);

fn ai<R>(f: impl FnOnce() -> R) -> R {
    while AI_LOCK.compare_exchange_weak(false, true, Ordering::Acquire, Ordering::Relaxed).is_err() {
        core::hint::spin_loop();
    }
    let r = f();
    AI_LOCK.store(false, Ordering::Release);
    r
}

static mut F0_DQ: [[f32; 256]; 3] = [[0.0; 256]; 3]; // the loaded preset's F0Net output: code -> value (F0Net::build_dq)
static mut PREP_H: [u32; 11] = [0; 11]; // TRACE: tok dur feats pos f0map f0out raw f0e tuned qc decmap
static mut GLIDE: f32 = 0.0; // log F0 the next piece starts below its contour (after a glitch), 0: none
static mut TC: [u8; phon::MAX_TOK] = [0; phon::MAX_TOK]; // each token's melody code
static mut SEGS: [(u16, u16); melody::MAX_SEG] = [(0, 0); melody::MAX_SEG];

fn fnv(p: *const u8, n: usize) -> u32 {
    (0..n).fold(0x811C_9DC5u32, |h, i| (h ^ unsafe { p.add(i).read_volatile() } as u32).wrapping_mul(0x0100_0193))
}

fn fnv_s<T>(v: &[T]) -> u32 {
    fnv(v.as_ptr() as *const u8, core::mem::size_of_val(v))
}

/// Every element of a KPU map in the AI SRAM (not the gaps between channels).
fn fnv_map(line: usize, ch: usize, h: usize, w: usize) -> u32 {
    let base = kpu::line_ptr(line);
    let mut a = 0x811C_9DC5u32;
    for c in 0..ch {
        for y in 0..h {
            for x in 0..w {
                a = (a ^ unsafe { base.add(kpu::offset(c, y, x, h, w)).read_volatile() } as u32).wrapping_mul(0x0100_0193);
            }
        }
    }
    a
}

/// How far prep has got (the hart 0 watchdog prints it): 1 G2P, 2 PhonemeNet, 3 maps, 4 F0Net, 5 F0Net readout,
/// 6 decoder map, 7 TuneGRU, 8 F0 codes, 9 done
static PREP_STAGE: AtomicU32 = AtomicU32::new(0);
static PREP_T: core::sync::atomic::AtomicUsize = core::sync::atomic::AtomicUsize::new(0);

/// The G2P check of a line (on hart 1 itself, or sent there when `on_hart1` is false): (note, cycles)
fn g2p_check(l: &Hdr, text: Option<&[u8]>, on_hart1: bool) -> (&'static str, u64) {
    let tok = unsafe { &(&*core::ptr::addr_of!(TOK))[..l.nt] };
    match text {
        Some(txt) => {
            let g0 = k210::cycles();
            let r = if on_hart1 { g2p_here(txt) } else { g2p_on_hart1(txt) };
            let note = match r {
                Some(gt) if gt == tok => "G2P tokens = the line's",
                Some(_) => "G2P TOKENS DIFFER from the line's",
                None => "G2P: line too long",
            };
            (note, k210::cycles() - g0)
        }
        None => ("no TEXTn.TXT", 0),
    }
}

#[inline(never)] // its frame must not sit under the G2P's
/// Err(frames) when the line is longer than the compiled chains (streamed text: the caller splits it further).
fn prep(x: &Ctx, l: &Hdr, g2p: (&'static str, u64), hook: &mut dyn FnMut(Stage)) -> Result<Prepped, usize> {
    let st = |k: u32| PREP_STAGE.store(k, Ordering::Relaxed);
    let tr = |k: usize, v: u32| unsafe { (*core::ptr::addr_of_mut!(PREP_H))[k] = v };
    st(1);
    let p0 = k210::cycles();
    let mut p = Prepped::default();
    let tok = unsafe { &(&*core::ptr::addr_of!(TOK))[..l.nt] };
    (p.g2p_note, p.cyc.g2p) = g2p;
    let f0n = x.f0nets[l.cl].as_ref().unwrap();
    let c0 = k210::cycles();
    let dur = unsafe { &mut (&mut *core::ptr::addr_of_mut!(DUR))[..l.nt] };
    st(2);
    let feats = x.phon.run(tok, l.cl, dur);
    st(3);
    p.cyc.phon = k210::cycles() - c0;
    hook(Stage::Phon(feats, dur));
    // frames and the position channels, then F0Net's input map ([features, position], fold_time, quantized) in the
    // AI SRAM
    let m0 = k210::cycles();
    let (nf, ph, pos) = unsafe { (&mut (&mut *core::ptr::addr_of_mut!(NF))[..], &mut (&mut *core::ptr::addr_of_mut!(PH))[..], &mut (&mut *core::ptr::addr_of_mut!(POS))[..]) };
    let td = maps::frames(dur, l.sr, l.hop, nf, ph);
    st(31);
    PREP_T.store(td, Ordering::Relaxed);
    let (h_f0, h) = (maps::fold_rows(td, f0n.chain.w, f0n.halo), maps::fold_rows(td, x.wid, x.halo));
    if l.t > 0 {
        assert!(td == l.t && h_f0 == l.h_f0 && h == l.h, "frames / rows differ from the host's");
    }
    if td > MAX_TD || h_f0 > f0n.chain.h_max || h > x.dec_hmax {
        return Err(td);
    }
    let l = &Hdr { t: td, h_f0, h, ..*l };
    p.hdr = *l;
    let t = td;
    st(32);
    maps::pos_channels(tok, &nf[..l.nt], ph, t, pos);
    if TRACE {
        tr(0, fnv_s(tok));
        tr(1, fnv_s(&*dur));
        tr(2, fnv_s(feats));
        tr(3, fnv_s(&pos[..maps::POS_CH * t]));
    }
    st(33);
    let feat = |c: usize, k: usize| feats[c * phon::LP + ph[k] as usize + 1];
    // the word melody (full_student.Melody): a row per segment (word or separator), its level code, 3 channels per frame
    let tc = unsafe { &mut *core::ptr::addr_of_mut!(TC) };
    if let Some(m) = x.melody {
        let e0 = k210::cycles();
        let sep = |k: usize| (1..=16).contains(&tok[k]);
        let segs = unsafe { &mut *core::ptr::addr_of_mut!(SEGS) };
        let (mut s, mut i) = (0, 0);
        while i < tok.len() {
            let mut j = i + 1;
            if !sep(i) {
                while j < tok.len() && !sep(j) {
                    j += 1;
                }
            }
            if s == melody::MAX_SEG {
                return Err(2 * MAX_FRAMES); // half the tokens next time
            }
            segs[s] = (i as u16, j as u16);
            s += 1;
            i = j;
        }
        let mut sf = [0.0f32; 16];
        m.read_s_frame(m.s_frame(l.cl).expect("melody has no such preset"), &mut sf);
        let mut rng = melody::LineRng::from_tokens(tok.iter().map(|&t| t as u32));
        m.run(s, |g, r| {
            let (a, b) = (segs[g].0 as usize, segs[g].1 as usize);
            for c in 0..phon::DIM {
                r[c] = (a..b).fold(0.0f32, |v, k| v + feats[c * phon::LP + k + 1]) / (b - a) as f32;
            }
            r[phon::DIM..phon::DIM + 16].copy_from_slice(&sf);
            let n: u32 = nf[a..b].iter().sum();
            r[phon::DIM + 16] = libm::logf(n.max(1) as f32) / 3.0;
            r[phon::DIM + 17] = if sep(a) { 0.0 } else { 1.0 };
        }, |g, lo| {
            let (a, b) = (segs[g].0 as usize, segs[g].1 as usize);
            let c = melody::pick(lo, melody::MELODY_TEMP, &mut rng); // a draw per segment, separators too: same stream as webtts
            tc[a..b].fill(if sep(a) { 0 } else { c as u8 });
        });
        p.melody = k210::cycles() - e0;
    }
    let tc = &*tc;
    let level = |c: usize, k: usize| -> f32 {
        let m = x.melody.unwrap();
        let code = tc[ph[k] as usize] as usize;
        let word = (code >= m.first) as u32 as f32;
        m.gain * match c {
            0 => ((code as f32 - m.first as f32) * m.bin - m.range) / 600.0 * word,
            1 => word,
            _ => (code == 0) as u32 as f32,
        }
    };
    ai(|| maps::fill(kpu::line_ptr(f0n.chain.src), f0n.chain.c_in, l.h_f0, f0n.chain.w, f0n.halo, t,
                     |c, k| if c < phon::DIM { feat(c, k) } else if c < phon::DIM + maps::POS_CH { pos[(c - phon::DIM) * t + k] } else { level(c - phon::DIM - maps::POS_CH, k) },
                     &f0n.in_scale, f0n.iq_scale, f0n.iq_zp));
    p.cyc.maps = k210::cycles() - m0;
    if TRACE {
        tr(4, ai(|| fnv_map(f0n.chain.src, f0n.chain.c_in, l.h_f0, f0n.chain.w)));
    }
    hook(Stage::F0Map);
    // pitch: F0Net -> raw -> decoder_f0e, then (with the decoder's input map in) TuneGRU
    st(4);
    let l1 = k210::cycles();
    ai(|| f0n.chain.run(l.h_f0));
    let l2 = k210::cycles();
    st(5);
    let raw = unsafe { &mut (&mut *core::ptr::addr_of_mut!(RAW))[..3 * t] };
    let f0e = unsafe { &mut (&mut *core::ptr::addr_of_mut!(F0E))[..3 * t] };
    ai(|| f0n.read(l.h_f0, t, raw));
    pitch::decoder_f0e(raw, t, 0.0, 0.0, f0e);
    if TRACE {
        tr(5, ai(|| fnv_map(f0n.chain.dst, 3, l.h_f0, f0n.chain.w)));
        tr(6, fnv_s(&*raw));
        tr(7, fnv_s(&*f0e));
    }
    let l3 = k210::cycles();
    hook(Stage::F0e(raw, f0e));
    // the decoder's input map (F0Net's activations are done with), TuneGRU on its PhonemeNet codes (frame i at
    // fold_time's row min(i / s, h - 1)), then F0E's codes into its F0 channels at every place fold_time puts each frame
    st(6);
    let m1 = k210::cycles();
    ai(|| maps::fill(kpu::line_ptr(x.dec_src), x.c_in, l.h, x.wid, x.halo, t, |c, k| if c < phon::DIM { feat(c, k) } else { 0.0 },
                     &x.dec_ins[..x.c_in], x.iq_scale, x.iq_zp));
    p.cyc.maps += k210::cycles() - m1;
    hook(Stage::DecMap);
    st(7);
    let l4 = k210::cycles();
    let (h, wid, c_in) = (l.h, x.wid, x.c_in);
    let s = wid - 2 * x.halo;
    let base = kpu::line_ptr(x.dec_src);
    x.tune.tune(|i, out| ai(|| {
        let row = (i / s).min(h - 1); // a line's last frames live only in the last row's halo columns
        for (c, v) in out.iter_mut().enumerate() {
            *v = unsafe { base.add(kpu::offset(c, row, i - row * s, h, wid)).read_volatile() };
        }
    }), f0e, t);
    let l5 = k210::cycles();
    hook(Stage::Tuned(f0e));
    st(8);
    let l6 = k210::cycles();
    let glide = unsafe { *core::ptr::addr_of!(GLIDE) };
    if glide != 0.0 {
        if let Some(v0) = (0..t).find(|&k| f0e[t + k] > 0.0) {
            for k in 0..GLIDE_FRAMES.min(t - v0) {
                let a = 1.0 - k as f32 / GLIDE_FRAMES as f32;
                f0e[v0 + k] -= glide * a * a;
            }
        }
    }
    let qc = unsafe { &mut (&mut *core::ptr::addr_of_mut!(QC))[..3 * t] };
    for (k, v) in qc.iter_mut().enumerate() {
        *v = pitch::quant_in(f0e[k], x.in_f0[k / t], x.iq_scale, x.iq_zp);
    }
    ai(|| {
        for c in 0..3 {
            for row in 0..h {
                for col in 0..wid.min(t.saturating_sub(row * s)) {
                    unsafe { base.add(kpu::offset(c_in - 3 + c, row, col, h, wid)).write_volatile(qc[c * t + row * s + col]) };
                }
            }
        }
    });
    if TRACE {
        tr(8, fnv_s(&*f0e));
        tr(9, fnv_s(&*qc));
        tr(10, ai(|| fnv_map(x.dec_src, x.c_in, l.h, x.wid)));
    }
    let l7 = k210::cycles();
    p.cyc.f0net = l2 - l1;
    p.cyc.pitch = (l3 - l2) + (l5 - l4) + (l7 - l6);
    p.tune = l5 - l4;
    p.total = l7 - p0;
    st(9);
    Ok(p)
}

/// What hart 1 prepares next: a test line (LINEn.BIN's header; its TEXTn.TXT at `text` if present), or the next piece
/// of the streamed text pending at `text` (PEND), spoken in preset `cl`.
#[derive(Clone, Copy)]
enum Src {
    Line(Hdr, Option<usize>),
    Stream(usize),
}

/// (Ctx address, the job, the text buffer's address)
static mut PREP_JOB: (usize, Src, usize) = (0, Src::Stream(0), 0);
/// None: the pending text held nothing speakable
static mut PREP_OUT: Option<Option<Prepped>> = None;
/// The streamed sentence still to speak: [offset, end) in the text buffer (hart 0 refills it once empty)
static mut PEND: (usize, usize) = (0, 0);
const STREAM_TOK: usize = 140; // tokens per piece: ~6 frames each, under the decoder's 896

fn prep_job() {
    unsafe {
        let (cx, src, tp) = *core::ptr::addr_of!(PREP_JOB);
        let x = &*(cx as *const Ctx);
        let r = match src {
            Src::Line(l, tl) => {
                let text = tl.map(|n| core::slice::from_raw_parts(tp as *const u8, n));
                // the G2P here, not under prep: its ~51 KB of stack plus prep's frames overflowed hart 1's 64 KB
                let g = g2p_check(&l, text, true);
                Some(prep(x, &l, g, &mut |_| {}).expect("test line longer than the chains"))
            }
            Src::Stream(cl) => stream_piece(x, cl, tp as *const u8),
        };
        *core::ptr::addr_of_mut!(PREP_OUT) = Some(r);
    }
}

/// The next piece of the pending sentence, prepared: the longest prefix whose tokens fit (normalize, frontend; else split
/// at the strongest punctuation near the middle, as g2p_check.Core.lines), shorter again if its frames don't fit the
/// chains. An unsplittable piece that doesn't fit is dropped, as on the host. None: nothing left.
#[inline(never)]
fn stream_piece(x: &Ctx, cl: usize, buf: *const u8) -> Option<Prepped> {
    let pend = unsafe { &mut *core::ptr::addr_of_mut!(PEND) };
    let tok = unsafe { &mut *core::ptr::addr_of_mut!(G2P_TOK) };
    let mut max_tok = STREAM_TOK;
    loop {
        let (off, end) = *pend;
        if off >= end {
            return None;
        }
        let raw = unsafe { core::slice::from_raw_parts(buf.add(off), end - off) };
        let g0 = k210::cycles();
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
        let g2p_cyc = k210::cycles() - g0;
        let mut next = off + n;
        while next < end && raw[next - off] == b' ' {
            next += 1;
        }
        let Some(nt) = nt else {
            pend.0 = next;
            continue;
        };
        unsafe { (&mut *core::ptr::addr_of_mut!(TOK))[..nt].copy_from_slice(&tok[..nt]) };
        let l = Hdr { hop: HOP, sr: SR, cl, nt, ..Hdr::default() };
        match prep(x, &l, ("streamed", g2p_cyc), &mut |_| {}) {
            Ok(mut p) => {
                pend.0 = next;
                p.text = (off, n);
                return Some(p);
            }
            // too many frames: the same text again with fewer tokens allowed
            Err(td) => max_tok = (nt * MAX_FRAMES / td).min(nt - 1).max(2),
        }
    }
}

/// The per-head-frame source parameters render_line reads (F0F, VF) from the decoder's F0 input
fn source_frames(f0e: &[f32], t_dec: usize) {
    let t2 = 2 * (t_dec - 1) + 1;
    assert!(t2 <= MAX_T2);
    let (f0f, vf) = unsafe { (&mut *core::ptr::addr_of_mut!(F0F), &mut *core::ptr::addr_of_mut!(VF)) };
    for t in 0..t2 {
        f0f[t] = libm::exp(up_row(&f0e[..t_dec], t_dec, t) as f64).max(50.0);
        vf[t] = 1.0 / (1.0 + libm::exp(-(up_row(&f0e[t_dec..2 * t_dec], t_dec, t) as f64)));
    }
}

fn both_harts(job: u32, mine: impl FnOnce()) {
    JOB.store(job, Ordering::Release);
    let g = GO.load(Ordering::Relaxed) + 1;
    GO.store(g, Ordering::Release);
    mine();
    while DONE.load(Ordering::Acquire) != g {}
}

// ---- the decoder's output in the AI SRAM ----
struct DecOut {
    dst: usize,   // output map, in 64-byte lines
    h: usize,     // folded rows of this line
    w: usize,     // frames per row
    halo: usize,
    zp: f32,
    inv_scale: f32,
    inv_out: [f32; CH], // 1 / out_scale[c]
    t: usize,           // decoder frames
    tag: [usize; 8], // the 8 cached frames live in DEC_CACHE
}

impl DecOut {
    /// Decoder frame i as f32 features, as tts_export dequantizes: ((q - zp) * (1 / scale)) * (1 / out_scale[c]).
    fn frame(&mut self, i: usize) -> &[f32; CH] {
        let slot = i % 8;
        let cache = unsafe { &mut *core::ptr::addr_of_mut!(DEC_CACHE) };
        if self.tag[slot] != i {
            let s = self.w - 2 * self.halo; // kpu.unfold_time: the row whose whole receptive field holds frame i
            let row = (if i < s + self.halo { 0 } else { (i - self.halo) / s }).min(self.h - 1);
            let col = i - row * s;
            let base = kpu::line_ptr(self.dst);
            ai(|| {
                for c in 0..CH {
                    let q = unsafe { base.add(kpu::offset(c, row, col, self.h, self.w)).read_volatile() } as f32;
                    cache[slot][c] = ((q - self.zp) * self.inv_scale) * self.inv_out[c];
                }
            });
            self.tag[slot] = i;
        }
        &cache[slot]
    }

    /// up_frames at head frame t (x2: centres kept, midpoints the mean), channel c.
    fn up(&mut self, t: usize, c: usize) -> f32 {
        let i0 = (t / 2).min(self.t - 2);
        let a = if t / 2 > self.t - 2 { 1.0 } else if t % 2 == 1 { 0.5 } else { 0.0 };
        let x0 = self.frame(i0)[c];
        let x1 = self.frame(i0 + 1)[c];
        (1.0 - a) * x0 + a * x1
    }
}

#[derive(Default)]
struct Cyc {
    load: u64,
    g2p: u64,   // text -> tokens (CPU)
    f0net: u64,
    phon: u64,  // PhonemeNet (CPU)
    maps: u64,  // frames, position channels, both input maps built in the AI SRAM
    check: u64, // the built maps vs the host's from SD (debug, not in the totals)
    pitch: u64, // F0Net readout, decoder_f0e, TuneGRU, F0 codes into the map
    kpu: u64,
    src: u64,
    up: u64,
    proj: u64,
    frames: u64,
    ola: u64,
    write: u64,
}

/// up_frames on a [T] f0e row at head frame t.
fn up_row(x: &[f32], t_dec: usize, t: usize) -> f32 {
    let i0 = (t / 2).min(t_dec - 2);
    let a = if t / 2 > t_dec - 2 { 1.0 } else if t % 2 == 1 { 0.5 } else { 0.0 };
    (1.0 - a) * x[i0] + a * x[i0 + 1]
}

/// Harmonic source state: per-sample F0 / voicing linear between head-frame centres, phase cumsum in f64.
struct Source {
    n: usize, // next sample to generate
    cum: f64,
}

impl Source {
    fn fill_to(&mut self, upto: usize, len: usize, h2: usize, t2: usize, sr: f64) {
        let src = unsafe { &mut *core::ptr::addr_of_mut!(SRC) };
        let (f0f, vf) = unsafe { (&*core::ptr::addr_of!(F0F), &*core::ptr::addr_of!(VF)) };
        let two_pi = 2.0 * core::f64::consts::PI;
        let (inv_h2, k_num, w_per_hz) = (1.0 / h2 as f64, 0.95 * sr / 2.0, two_pi / sr);
        while self.n < upto.min(len) {
            let n = self.n;
            let i0 = (n / h2).min(t2 - 2);
            let a = n as f64 * inv_h2 - i0 as f64;
            let f0 = (1.0 - a) * f0f[i0] + a * f0f[i0 + 1];
            let v = (1.0 - a) * vf[i0] + a * vf[i0 + 1];
            self.cum += w_per_hz * f0;
            let phi = self.cum - two_pi * libm::floor(self.cum / two_pi);
            let k = libm::floor(k_num / f0).max(1.0);
            let den = sin_f64(phi * 0.5);
            let e = if den.abs() > 1e-6 { sin_f64(k * phi * 0.5) * sin_f64((k + 1.0) * phi * 0.5) / den } else { 0.0 };
            src[n % SRC_RING] = (e * v) as f32;
            self.n += 1;
        }
    }
}

/// Renders one line whose decoder output is in the AI SRAM; streams int16 samples to `out`. Returns samples.
/// The line's audio out of the decoder's output (source_frames first). Projection and frames split with hart 1 when
/// it is idle; while it prepares the next line hart 0 does them alone.
fn render_line(dec: &mut DecOut, dw: &[f32], dwb: &[f32], hop: usize, sr: usize, cyc: &mut Cyc,
               out: &mut dyn FnMut(&[i16])) -> usize {
    let t_dec = dec.t;
    let t2 = 2 * (t_dec - 1) + 1;
    let h2 = hop / 2;
    let len = (t_dec - 1) * hop;
    assert!(t2 <= MAX_T2 && h2 * FB + NFFT <= ACC_N);
    let mut source = Source { n: 0, cum: 0.0 };
    let acc = unsafe { &mut *core::ptr::addr_of_mut!(ACC) };
    for v in acc.iter_mut() {
        *v = 0.0;
    }
    let mut acc_base = 0usize; // padded sample index of acc[0]
    let pcm = unsafe { &mut *core::ptr::addr_of_mut!(PCM) };
    let mut npcm = 0usize;
    let mut done = 0usize; // output samples finished
    let xt = unsafe { &mut *core::ptr::addr_of_mut!(XT) };
    let frames = unsafe { (*core::ptr::addr_of_mut!(FRAMES)).as_mut().unwrap() };
    frames.len = len;
    frames.h2 = h2;
    let win = frames.win;
    let u = unsafe { &mut *core::ptr::addr_of_mut!(UP) }; // up-sampled head inputs, frames t0 - 1 .. t0 + FB
    let mut t0 = 0;
    while t0 < t2 {
        let nf = FB.min(t2 - t0);
        // the source this chunk reads: up to its last frame's centre + HALF (reflected tail: the line's last samples)
        let ca = k210::cycles();
        let need = if t0 + nf >= t2 { len } else { (t0 + nf - 1) * h2 + HALF + 1 };
        source.fill_to(need, len, h2, t2, sr as f64);
        let cb = k210::cycles();
        // head inputs: up-sampled decoder frames, depthwise 3-tap with zero padding (head_ref order: ((a + b) + c) + bias)
        for k in 0..FB + 2 {
            let t = t0 as isize - 1 + k as isize;
            for c in 0..CH {
                u[k][c] = if t >= 0 && (t as usize) < t2 { dec.up(t as usize, c) } else { 0.0 };
            }
        }
        for f in 0..FB {
            for c in 0..CH {
                xt[c][f] = if f < nf { u[f][c] * dw[c * 3] + u[f + 1][c] * dw[c * 3 + 1] + u[f + 2][c] * dw[c * 3 + 2] + dwb[c] } else { 0.0 };
            }
        }
        let cc = k210::cycles();
        if hart1_idle() {
            both_harts(JOB_DOWN, || down_rows(0, RANK / 2));
        } else {
            down_rows(0, RANK);
        }
        if hart1_idle() {
            both_harts(JOB_PROJ, || proj_rows(0, SPLIT));
        } else {
            proj_rows(0, OUT);
        }
        let cd = k210::cycles();
        frames.t0 = t0;
        frames.nf = nf;
        if hart1_idle() {
            both_harts(JOB_FRAMES, || frames_for(0));
        } else {
            frames_for(0);
            frames_for(1);
        }
        let ce = k210::cycles();
        // overlap-add, then release the samples no later frame touches (padded index < (t0 + nf) h2)
        let yb = unsafe { &*core::ptr::addr_of!(YB) };
        for f in 0..nf {
            let o = (t0 + f) * h2 - acc_base;
            for n in 0..NFFT {
                acc[o + n] += yb[f][n];
            }
        }
        let fin = if t0 + nf >= t2 { len + HALF } else { (t0 + nf) * h2 }; // padded samples final up to here
        let mut cw = 0u64;
        for p in acc_base..fin {
            if p >= HALF && p < HALF + len {
                let mut env = 0.0f32; // the summed squared window at p, exact at the edges
                let tlo = if p + 1 > NFFT { (p + 1 - NFFT + h2 - 1) / h2 } else { 0 };
                let thi = (p / h2).min(t2 - 1);
                for t in tlo..=thi {
                    let w = win[p - t * h2];
                    env += w * w;
                }
                let a = acc[p - acc_base];
                let y = if env > 1e-11 { a / env } else { a };
                pcm[npcm] = roundf(y.clamp(-1.0, 1.0) * 32767.0) as i16;
                npcm += 1;
                done += 1;
                if npcm == PCM_BUF {
                    let w0 = k210::cycles();
                    out(&pcm[..npcm]);
                    cw += k210::cycles() - w0;
                    npcm = 0;
                }
            }
        }
        if !SAVE_OUT && npcm > 0 {
            // to the speaker every chunk: holding PCM_BUF samples back would leave the ring nearly empty mid-line
            let w0 = k210::cycles();
            out(&pcm[..npcm]);
            cw += k210::cycles() - w0;
            npcm = 0;
        }
        let keep = acc_base + ACC_N - fin;
        acc.copy_within(fin - acc_base.., 0);
        for v in acc[keep.min(ACC_N)..].iter_mut() {
            *v = 0.0;
        }
        acc_base = fin;
        let cf = k210::cycles();
        cyc.src += cb - ca;
        cyc.up += cc - cb;
        cyc.proj += cd - cc;
        cyc.frames += ce - cd;
        cyc.ola += cf - ce - cw;
        cyc.write += cw;
        t0 += FB;
    }
    if npcm > 0 {
        let w0 = k210::cycles();
        out(&pcm[..npcm]);
        cyc.write += k210::cycles() - w0;
    }
    done
}

/// A KPU chain from a KPN2 bundle (no cases).
struct Chain {
    n: usize,
    layers: [[u64; 12]; MAX_LAYERS],
    blob: u32, // bus address
    src: usize,
    dst: usize,
    c_in: usize,
    c_out: usize,
    h_max: usize,
    w: usize,
}

impl Chain {
    fn run(&self, h: usize) {
        let mut lh = [[0u64; 12]; MAX_LAYERS];
        for (d, l) in lh.iter_mut().zip(self.layers[..self.n].iter()) {
            *d = kpu::with_height(l, h);
        }
        kpu::run_chain(&lh[..self.n], self.blob, 2_000_000).expect("KPU timeout");
    }
}

/// One preset's F0Net: its chain and output dequantization (F0Qc.BIN).
struct F0Net {
    chain: Chain,
    halo: usize,
    scale: f64,
    zp: f64,
    out_scale: [f32; 3],
    out_shift: [f32; 3],
    in_scale: [f32; 256], // its input map's quantization (the device builds the map)
    iq_scale: f32,
    iq_zp: u32,
}

impl F0Net {
    /// [3][t] raw contour out of the AI SRAM: kpu.unfold_time, then (dq(y) - out_shift) / out_scale (f64, as the host).
    fn read(&self, h: usize, t: usize, raw: &mut [f32]) {
        let dq = unsafe { &*core::ptr::addr_of!(F0_DQ) };
        let (w, halo) = (self.chain.w, self.halo);
        let s = w - 2 * halo;
        let base = kpu::line_ptr(self.chain.dst);
        for i in 0..t {
            let row = (if i < s + halo { 0 } else { (i - halo) / s }).min(h - 1);
            let col = i - row * s;
            for c in 0..3 {
                let q = unsafe { base.add(kpu::offset(c, row, col, h, w)).read_volatile() } as usize;
                raw[c * t + i] = dq[c][q];
            }
        }
    }

    /// F0_DQ for this preset: code -> raw value (f64, as the host). Hart 0, hart 1 idle, each entry computed until two
    /// agree: on the board this sequence has returned NaN about once per 60K values while both harts were busy.
    fn build_dq(&self) {
        let dq = unsafe { &mut *core::ptr::addr_of_mut!(F0_DQ) };
        let v = |c: usize, q: usize| (((q as f64 - self.zp) / self.scale - self.out_shift[c] as f64) / self.out_scale[c] as f64) as f32;
        for c in 0..3 {
            for q in 0..256 {
                let mut a = v(c, q);
                loop {
                    let b = v(c, q);
                    if a.to_bits() == b.to_bits() {
                        break;
                    }
                    a = b;
                }
                dq[c][q] = a;
            }
        }
    }

}

/// Reads a KPN2 bundle `$name`: header + layer words, the blob straight to `$buf` (256-aligned) via the uncached alias.
/// Bytes of a map in the AI SRAM that differ from the host's image in the LINE file (read through SMALL).
macro_rules! map_diff {
    ($rd:expr, $e:expr, $small:expr, $off:expr, $base:expr, $len:expr) => {{
        let (mut n, mut k) = (0usize, 0usize);
        while k < $len {
            let m = ($len - k).min($small.len());
            $rd.read(&$e, ($off + k) as u32, &mut $small[..m]).expect("read host map");
            for j in 0..m {
                n += (unsafe { $base.add(k + j).read_volatile() } != $small[j]) as usize;
            }
            k += m;
        }
        n
    }};
}

macro_rules! load_chain {
    ($rd:expr, $dir:expr, $name:expr, $buf:expr, $small:expr) => {{
        let e = $dir.find_directory_entry($name).expect($name);
        let small: &mut [u8] = $small;
        $rd.read(&e, 0, &mut small[..40]).expect("read KPN");
        assert_eq!(&small[..4], b"KPN2");
        let f = |b: &[u8], i: usize| u32_at(b, 4 + 4 * i);
        let mut ch = Chain { n: f(small, 0), layers: [[0; 12]; MAX_LAYERS], blob: 0, src: f(small, 3), dst: f(small, 4), c_in: f(small, 5),
                             c_out: f(small, 6), h_max: f(small, 7), w: f(small, 8) };
        let blob_len = f(small, 2);
        assert!(ch.n <= MAX_LAYERS);
        $rd.read(&e, 40, &mut small[..ch.n * 96]).expect("read layers");
        for (l, words) in ch.layers[..ch.n].iter_mut().enumerate() {
            for (k, w) in words.iter_mut().enumerate() {
                *w = u64::from_le_bytes(small[(l * 12 + k) * 8..][..8].try_into().unwrap());
            }
        }
        let buf: &mut [u8] = $buf;
        assert!(blob_len <= buf.len() && buf.as_ptr() as usize % 256 == 0, "{} blob {} B", $name, blob_len);
        let bp = k210::dmac::uncached(buf.as_mut_ptr());
        $rd.read(&e, (40 + ch.n * 96) as u32, unsafe { core::slice::from_raw_parts_mut(bp, blob_len) }).expect("read blob");
        ch.blob = kpu::bus_addr(bp);
        (ch, blob_len)
    }};
}

fn f32_at(b: &[u8], o: usize) -> f32 {
    f32::from_le_bytes(b[o..o + 4].try_into().unwrap())
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    let hz = kpu::init();
    k210::dmac::init();
    let cpu = sysctl::cpu_hz();
    screen::init(cpu);
    screen::log_fmt(format_args!("[    0.000] k210: 2 harts at {} MHz, KPU {} MHz", cpu / 1_000_000, hz / 1_000_000));
    println!("\nttsrun: F0Net + decoder (KPU), TuneGRU + spectral head (CPU), cpu {} MHz, kpu {} MHz", cpu / 1_000_000, hz / 1_000_000);
    k210_rt::start_hart1(hart1);
    let (vm, _) = match dock::sd() {
        Ok(v) => v,
        Err(e) => {
            println!("SD init failed: {e:?}");
            k210::idle()
        }
    };
    screen::log_fmt(format_args!("[    0.012] sd: card up"));
    let vol = vm.open_volume(VolumeIdx(0)).expect("volume");
    let root = vol.open_root_dir().expect("root");
    let dir = root.open_dir(SD_DIR).expect("/TTS (push it with sdsync)");
    let mut rd = dock::sd::FastReader::new(&vm).expect("fast reader");
    if !SAVE_OUT && SPEAKER {
        let mut db = GAIN_DB;
        if let Ok(f) = dir.open_file_in_dir("GAIN.TXT", Mode::ReadOnly) {
            let mut b = [0u8; 16];
            let n = f.read(&mut b).unwrap_or(0);
            let (neg, d) = if b[..n].first() == Some(&b'-') { (true, &b[1..n]) } else { (false, &b[..n]) };
            let v = d.iter().take_while(|c| c.is_ascii_digit()).fold(0i32, |a, &c| a * 10 + (c - b'0') as i32);
            db = if neg { -v } else { v };
        }
        match audio::start(db) {
            Some(rate) => println!("speaker: I2S1 at {rate} Hz, gain {} dB", db.min(0)),
            None => {
                println!("speaker: I2S rate off by more than 2%, not playing");
                k210::idle()
            }
        }
    }
    let small = unsafe { &mut (*core::ptr::addr_of_mut!(SMALL)).0 };
    let c0 = k210::cycles();
    // the G2P first, staged in BLOB (through the uncached alias, as the decoder's blob goes there next): it copies what it
    // keeps into its own heap
    let blob_buf = unsafe { &mut (*core::ptr::addr_of_mut!(BLOB)).0 };
    let e = dir.find_directory_entry("G2P.BIN").expect("G2P.BIN");
    assert!(e.size as usize <= blob_buf.len());
    let stage = unsafe { core::slice::from_raw_parts_mut(k210::dmac::uncached(blob_buf.as_mut_ptr()), e.size as usize) };
    rd.read(&e, 0, stage).expect("read G2P.BIN");
    let so = (e.size as usize).div_ceil(64) * 64;
    let scratch = unsafe { core::slice::from_raw_parts_mut(k210::dmac::uncached(blob_buf.as_mut_ptr().add(so)), 64 << 10) };
    let g2p_heap = g2p::init(stage, scratch);
    let g2p_ms = (k210::cycles() - c0) * 1000 / cpu as u64;
    let boot_t = |c: u64| c as f64 / cpu as f64;
    screen::log_fmt(format_args!("[{:9.3}] espeak: G2P, heap {} KB", boot_t(k210::cycles() - c0), g2p_heap >> 10));
    // decoder chain and its output dequantization + input quantization (DECQ v2)
    let (dec_chain, blob_len) = load_chain!(rd, dir, "DEC.KPN", &mut blob_buf[..], &mut small[..]);
    let (c_in, wid) = (dec_chain.c_in, dec_chain.w);
    assert!(dec_chain.c_out == CH);
    screen::log_fmt(format_args!("[{:9.3}] kpu: decoder, {} layers, {} KB", boot_t(k210::cycles() - c0), dec_chain.n, blob_len >> 10));
    let e = dir.find_directory_entry("DECQ.BIN").expect("DECQ.BIN");
    rd.read(&e, 0, &mut small[..e.size as usize]).expect("read DECQ");
    assert_eq!(u32_at(small, 0), 0x51434544, "DECQ magic");
    let (w, halo) = (u32_at(small, 4), u32_at(small, 8));
    assert!(w == wid && u32_at(small, 12) == c_in && u32_at(small, 16) == CH);
    assert!(e.size as usize == 28 + 4 * CH + 4 * c_in + 8, "DECQ v2 (tts_export.py --full)");
    let scale = f32_at(small, 20);
    let zp = u32_at(small, 24) as f32;
    let mut inv_out = [0.0f32; CH];
    for (c, v) in inv_out.iter_mut().enumerate() {
        *v = 1.0 / f32_at(small, 28 + 4 * c);
    }
    let io = 28 + 4 * CH;
    let in_f0 = [f32_at(small, io + 4 * (c_in - 3)), f32_at(small, io + 4 * (c_in - 2)), f32_at(small, io + 4 * (c_in - 1))];
    let (iq_scale, iq_zp) = (f32_at(small, io + 4 * c_in), u32_at(small, io + 4 * c_in + 4) as u32);
    assert!(c_in <= 256);
    let dec_ins = unsafe { &mut *core::ptr::addr_of_mut!(DEC_INS) };
    for (k, v) in dec_ins[..c_in].iter_mut().enumerate() {
        *v = f32_at(small, io + 4 * k);
    }
    // F0Net, every preset on the card: its chain and quantization stay, its blob is loaded per line (into F0BLOB)
    let f0nets = unsafe { &mut *core::ptr::addr_of_mut!(F0NETS) };
    let f0buf = unsafe { &mut (*core::ptr::addr_of_mut!(F0BLOB)).0 };
    let mut f0max = 0usize;
    let mut presets = 0;
    for c in 0..N_PRESETS {
        let kn = [b'F', b'0', b'P', b'0' + c as u8, b'.', b'K', b'P', b'N'];
        let qn = [b'F', b'0', b'Q', b'0' + c as u8, b'.', b'B', b'I', b'N'];
        let (kn, qn) = (core::str::from_utf8(&kn).unwrap(), core::str::from_utf8(&qn).unwrap());
        if dir.find_directory_entry(kn).is_err() {
            continue;
        }
        let (chain, len) = load_chain!(rd, dir, kn, &mut f0buf[..], &mut small[..]);
        f0max = f0max.max(len);
        let e = dir.find_directory_entry(qn).expect("F0Qc.BIN");
        rd.read(&e, 0, &mut small[..e.size as usize]).expect("read F0Q");
        assert_eq!(u32_at(small, 0), 0x3251_3046, "F0Q2 magic (tts_export.py --full)");
        assert!(u32_at(small, 4) == chain.w && u32_at(small, 12) == chain.c_in && chain.c_out == 3 && chain.c_in <= 256);
        assert_eq!(e.size as usize, 48 + 4 * chain.c_in + 8, "F0Q2 size");
        let g = |k: usize| f32_at(small, 24 + 4 * k);
        let mut in_scale = [0.0f32; 256];
        for (k, v) in in_scale[..chain.c_in].iter_mut().enumerate() {
            *v = f32_at(small, 48 + 4 * k);
        }
        let (iq_scale, iq_zp) = (f32_at(small, 48 + 4 * chain.c_in), u32_at(small, 52 + 4 * chain.c_in) as u32);
        f0nets[c] = Some(F0Net { halo: u32_at(small, 8), scale: f32_at(small, 16) as f64, zp: u32_at(small, 20) as f64,
                                 out_scale: [g(0), g(1), g(2)], out_shift: [g(3), g(4), g(5)], in_scale, iq_scale, iq_zp, chain });
        presets += 1;
    }
    screen::log_fmt(format_args!("[{:9.3}] kpu: F0Net, {presets} voices", boot_t(k210::cycles() - c0)));
    // int8 head, then TuneGRU
    let wts = unsafe { &mut (*core::ptr::addr_of_mut!(WTS)).0 };
    let e = dir.find_directory_entry("HEAD8.BIN").expect("HEAD8.BIN");
    let hlen = e.size as usize;
    rd.read(&e, 0, &mut wts[..hlen]).expect("read HEAD8");
    assert_eq!(u32_at(wts, 0), 0x39414548, "HEA9 magic");
    assert!(u32_at(wts, 4) == CH && u32_at(wts, 8) == BINS && u32_at(wts, 12) == 2 && u32_at(wts, 16) == RANK, "built for ch {CH}, bins {BINS}, up 2, rank {RANK}");
    let so = 20 + CH * 16; // down's row scales, then the projection's scales and biases
    let qo = (so + RANK * 4 + OUT * 8 + 63) / 64 * 64;
    let po = (qo + RANK * CH + 63) / 64 * 64;
    assert_eq!(hlen, po + OUT * RANK, "HEAD8 size");
    let to = (hlen + 63) / 64 * 64;
    let e = dir.find_directory_entry("TUNEG.BIN").expect("TUNEG.BIN");
    rd.read(&e, 0, &mut wts[to..to + e.size as usize]).expect("read TUNEG");
    let wts: &'static [u8] = wts;
    let dw = f32s(wts, 20, CH * 3);
    let dwb = f32s(wts, 20 + CH * 12, CH);
    let dq = unsafe { core::slice::from_raw_parts(wts.as_ptr().add(qo) as *const i8, RANK * CH) };
    let q = unsafe { core::slice::from_raw_parts(wts.as_ptr().add(po) as *const i8, OUT * RANK) };
    unsafe {
        *core::ptr::addr_of_mut!(WEIGHTS) = Some(Weights { dq, ds: f32s(wts, so, RANK), q, s: f32s(wts, so + RANK * 4, OUT), b: f32s(wts, so + RANK * 4 + OUT * 4, OUT) })
    };
    let tune = pitch::TuneG::parse(&wts[to..to + e.size as usize]);
    let phon_at = (to + e.size as usize + 63) / 64 * 64;
    let wts = unsafe { &mut (*core::ptr::addr_of_mut!(WTS)).0 };
    let e = dir.find_directory_entry("PHONW.BIN").expect("PHONW.BIN");
    assert!(phon_at + e.size as usize <= wts.len(), "PHONW.BIN doesn't fit in WTS");
    rd.read(&e, 0, &mut wts[phon_at..phon_at + e.size as usize]).expect("read PHONW");
    let wts: &'static [u8] = wts;
    let phon = phon::Phon::parse(&wts[phon_at..phon_at + e.size as usize]);
    screen::log_fmt(format_args!("[{:9.3}] cpu: PhonemeNet, TuneGRU, head rank {RANK}", boot_t(k210::cycles() - c0)));
    // the word melody, into the AI SRAM above the maps
    let melo = dir.find_directory_entry("MELQ.BIN").ok().map(|e| {
        assert!(e.size as usize <= melody::MAX_BYTES);
        let dst = unsafe { core::slice::from_raw_parts_mut(kpu::line_ptr(melody::AI_LINE), e.size as usize) };
        rd.read(&e, 0, dst).expect("read MELQ");
        melody::Melody::parse()
    });
    // a level-conditioned F0Net (tts_export --full --level: c_in = features + position + 3) needs the melody: without
    // it prep's `level` closure unwraps None on hart 1 (hart 1 panics mid-prep and hart 0 waits for it for good)
    for f in f0nets.iter().flatten() {
        assert!(f.chain.c_in <= phon::DIM + maps::POS_CH || melo.is_some(), "F0Pc.KPN reads word-level channels: MELQ.BIN is needed");
        assert!(f.chain.c_in <= phon::DIM + maps::POS_CH + 3, "F0Pc.KPN has more input channels than prep builds");
    }
    screen::log_fmt(format_args!("[{:9.3}] cpu: word melody in AI SRAM", boot_t(k210::cycles() - c0)));
    let ms = (k210::cycles() - c0) * 1000 / cpu as u64;
    println!("loaded: G2P (heap {} KB, {g2p_ms} ms); decoder {} layers, blob {blob_len} B, {c_in} -> {CH} ch, compiled {} x {wid}, halo {halo}; F0Net {presets} presets (blobs up to {f0max} B); head (int8); TuneGRU; PhonemeNet; {ms} ms",
             g2p_heap >> 10, dec_chain.n, dec_chain.h_max);
    let mut dq_for = usize::MAX; // the preset F0_DQ is built for
    let mut f0_loaded = usize::MAX; // the preset whose blob F0BLOB holds (the last one loaded above)
    for c in (0..N_PRESETS).rev() {
        if f0nets[c].is_some() {
            f0_loaded = c;
            break;
        }
    }
    let mut win = [0.0f32; NFFT];
    for (k, w) in win.iter_mut().enumerate() {
        *w = (0.5 - 0.5 * libm::cos(2.0 * core::f64::consts::PI * k as f64 / NFFT as f64)) as f32;
    }
    unsafe { *core::ptr::addr_of_mut!(FRAMES) = Some(Frames { fft: Fft::new(), win, len: 0, h2: 0, t0: 0, nf: 0 }) };
    let ctx = Ctx { phon: &phon, tune: &tune, f0nets, dec_src: dec_chain.src, c_in, wid, halo, dec_ins: &dec_ins[..],
                    iq_scale, iq_zp, in_f0, dec_hmax: dec_chain.h_max, melody: melo.as_ref() };
    let pipelined = !SAVE_OUT; // check mode: prep inline with the map checks and the PHONn / F0En dumps
    const TEXT_AT: usize = 8 << 10; // TEXTn.TXT in SMALL (headers, layer words and map checks stay below)
    // the preset's F0Net blob into F0BLOB, unless it is there (hart 0, hart 1 idle)
    macro_rules! load_f0 {
        ($cl:expr) => {{
            let cl: usize = $cl;
            if f0_loaded != cl {
                let kn = [b'F', b'0', b'P', b'0' + cl as u8, b'.', b'K', b'P', b'N'];
                let (chain, _) = load_chain!(rd, dir, core::str::from_utf8(&kn).unwrap(), &mut f0buf[..], &mut small[..TEXT_AT]);
                assert!(chain.blob == f0nets[cl].as_ref().unwrap().chain.blob);
                f0_loaded = cl;
                dq_for = usize::MAX;
            }
            if dq_for != cl {
                f0nets[cl].as_ref().unwrap().build_dq();
                dq_for = cl;
            }
        }};
    }
    // a line's inputs off the card (hart 0, hart 1 idle): header, tokens into TOK, text into SMALL, its F0Net blob
    macro_rules! read_line {
        ($i:expr) => {{
            let r0 = k210::cycles();
            let mut name = *b"LINE0.BIN";
            name[4] = b'0' + $i as u8;
            match dir.find_directory_entry(core::str::from_utf8(&name).unwrap()) {
                Err(_) => None,
                Ok(e) => {
                    rd.read(&e, 0, &mut small[..40]).expect("read LINE header");
                    assert_eq!(u32_at(small, 0), 0x344E494C, "LIN4 magic (tts_export.py --full)");
                    let g = |k: usize| u32_at(small, 4 * k);
                    let l = Hdr { t: g(1), hop: g(2), sr: g(3), cl: g(4), h_f0: g(5), h: g(6), f0_bytes: g(7), map_bytes: g(8), nt: g(9) };
                    assert!(l.nt <= phon::MAX_TOK && phon.has_preset(l.cl) && l.hop == HOP && l.sr == SR);
                    let f0n = f0nets.get(l.cl).and_then(|p| p.as_ref()).expect("no F0Net for the line's preset");
                    assert!(l.t <= MAX_T && l.h <= dec_chain.h_max && l.h_f0 <= f0n.chain.h_max);
                    // the host's maps are optional (0 bytes: tokens-only line), only to check the device's
                    assert!(l.f0_bytes == 0 || l.f0_bytes == kpu::map_lines(f0n.chain.c_in, l.h_f0, f0n.chain.w) * 64);
                    assert!(l.map_bytes == 0 || l.map_bytes == kpu::map_lines(c_in, l.h, wid) * 64);
                    let tok = unsafe { &mut (&mut *core::ptr::addr_of_mut!(TOK))[..l.nt] };
                    rd.read(&e, 40, unsafe { core::slice::from_raw_parts_mut(tok.as_mut_ptr() as *mut u8, 2 * l.nt) }).expect("read tokens");
                    let mut tn = *b"TEXT0.TXT";
                    tn[4] = b'0' + $i as u8;
                    let text = match dir.find_directory_entry(core::str::from_utf8(&tn).unwrap()) {
                        Ok(te) if te.size as usize <= (g2p::MAX_TEXT).min(small.len() - TEXT_AT) => {
                            rd.read(&te, 0, &mut small[TEXT_AT..TEXT_AT + te.size as usize]).expect("read TEXT");
                            Some(te.size as usize)
                        }
                        _ => None,
                    };
                    load_f0!(l.cl);
                    Some((l, e, text, k210::cycles() - r0))
                }
            }
        }};
    }
    let text_ptr = unsafe { (*core::ptr::addr_of_mut!(SMALL)).0.as_ptr().add(TEXT_AT) as usize };
    // the source: /TTS/BOOK.TXT streamed (tools/k210/book.py: '# title', then a sentence per line, blank lines between
    // paragraphs), or the test lines LINEn.BIN
    let book = if pipelined { dir.find_directory_entry("BOOK.TXT").ok() } else { None };
    let mut book_at = 0u32;
    // /TTS/CAPTURE.TXT = N: the first N streamed pieces go to /TTS/Snnn.RAW instead of the speaker (to look at the samples)
    let mut capture = 0usize;
    if let (Some(_), Ok(f)) = (&book, dir.open_file_in_dir("CAPTURE.TXT", Mode::ReadOnly)) {
        let mut b = [0u8; 8];
        let n = f.read(&mut b).unwrap_or(0);
        capture = b[..n].iter().take_while(|c| c.is_ascii_digit()).fold(0, |a, &c| a * 10 + (c - b'0') as usize);
    }
    // the voice, and glitches: a sentence may end in static and come back in another voice
    let mut voice = if capture > 0 { CAPTURE_PRESET } else { STREAM_PRESET };
    let (mut rng, mut glitch_next, mut title) = (0x2545_F491u32, false, [b' '; 24]);
    if book.is_some() {
        println!("streaming /{SD_DIR}/BOOK.TXT, preset {voice}{}", if capture > 0 { ", capturing to Snnn.RAW" } else { "" });
    }
    // the book's next sentence into the text buffer as PEND (false: the book is over); its paragraph break, if any
    macro_rules! read_sentence {
        () => {{
            let be = book.as_ref().unwrap();
            let buf = &mut small[TEXT_AT..TEXT_AT + g2p::MAX_TEXT];
            let mut para = false;
            loop {
                if book_at >= be.size {
                    break None;
                }
                let n = ((be.size - book_at) as usize).min(buf.len());
                rd.read(be, book_at, &mut buf[..n]).expect("read BOOK");
                let len = buf[..n].iter().position(|&c| c == b'\n').unwrap_or(n);
                book_at += (len + (len < n) as usize) as u32;
                let mut end = len;
                while end > 0 && (buf[end - 1] == b'\r' || buf[end - 1] == b' ') {
                    end -= 1;
                }
                if end == 0 {
                    para = true;
                } else if buf[0] == b'#' {
                    println!("book: {}", core::str::from_utf8(&buf[1..end]).unwrap_or("?").trim());
                    let t = core::str::from_utf8(&buf[1..end]).unwrap_or("?").trim().as_bytes();
                    let m = t.iter().position(|&c| c == b';').unwrap_or(t.len()).min(title.len()); // "Moby-Dick; or, ..."
                    title[..m].copy_from_slice(&t[..m]);
                } else {
                    // a short sentence goes with the next one of its paragraph: alone, it ends before the next piece's prep can
                    let mut next = len + 1;
                    while end < FUSE_BELOW && next < n {
                        let Some(raw) = buf[next..n].iter().position(|&c| c == b'\n') else { break };
                        let mut nl = raw;
                        while nl > 0 && (buf[next + nl - 1] == b'\r' || buf[next + nl - 1] == b' ') {
                            nl -= 1;
                        }
                        if nl == 0 || buf[next] == b'#' || end + 1 + nl > FUSE_MAX {
                            break; // the paragraph ends, or it wouldn't fit
                        }
                        buf[end] = b' ';
                        buf.copy_within(next..next + nl, end + 1);
                        end += 1 + nl;
                        next += raw + 1;
                        book_at += raw as u32 + 1;
                    }
                    unsafe { *core::ptr::addr_of_mut!(PEND) = (0, end) };
                    break Some(para);
                }
            }
        }};
    }
    // the next job: its inputs read (hart 1 idle), started on hart 1 when pipelined. -> (source, SD cycles)
    macro_rules! queue {
        ($i:expr) => {{
            let r0 = k210::cycles();
            if book.is_some() {
                let (off, end) = unsafe { *core::ptr::addr_of!(PEND) };
                let new_sentence = off >= end;
                let para = if off < end { Some(false) } else { read_sentence!() };
                para.map(|para| {
                    let mut next = || {
                        rng ^= rng << 13;
                        rng ^= rng >> 17;
                        rng ^= rng << 5;
                        rng
                    };
                    glitch_next = capture == 0 && GLITCH_EVERY > 0 && new_sentence && $i > 0 && next() % GLITCH_EVERY == 0;
                    let mut glide = 0.0;
                    if glitch_next {
                        let v = VOICES[next() as usize % (VOICES.len() - 1)];
                        voice = if v == voice { VOICES[VOICES.len() - 1] } else { v };
                        glide = (200 + next() % 300) as f32 * (core::f32::consts::LN_2 / 1200.0); // 200-500 cents
                    }
                    unsafe { *core::ptr::addr_of_mut!(GLIDE) = glide };
                    load_f0!(voice);
                    unsafe { *core::ptr::addr_of_mut!(PREP_JOB) = (&ctx as *const Ctx as usize, Src::Stream(voice), text_ptr) };
                    hart1_start(JOB_PREP);
                    (Q::Stream(para), k210::cycles() - r0)
                })
            } else {
                read_line!($i).map(|(l, e, text, load)| {
                    if pipelined {
                        unsafe { *core::ptr::addr_of_mut!(PREP_JOB) = (&ctx as *const Ctx as usize, Src::Line(l, text), text_ptr) };
                        hart1_start(JOB_PREP);
                    }
                    (Q::Line(l, e, text), load)
                })
            }
        }};
    }
    enum Q {
        Line(Hdr, embedded_sdmmc::DirEntry, Option<usize>),
        Stream(bool), // a paragraph starts here
    }
    let mut queued = queue!(0usize);
    screen::log_fmt(format_args!("[{:9.3}] tts: {}", boot_t(k210::cycles() - c0), "ready"));
    screen::logo_and_main(&title);
    let mut i = 0usize;
    while let Some((q, load)) = queued {
        let mut cyc = Cyc::default();
        cyc.load = load;
        let (mut f0_diff, mut dec_diff, mut dumps_ok) = (0usize, 0usize, true);
        let w0 = k210::cycles();
        let pr = if pipelined {
            let mut warn = w0 + 5 * cpu as u64;
            while !hart1_idle() {
                screen::tick();
                if k210::cycles() > warn {
                    println!("  waiting for hart 1: prep stage {}, line {i}, frames {}", PREP_STAGE.load(Ordering::Relaxed),
                             PREP_T.load(core::sync::atomic::Ordering::Relaxed));
                    k210_rt::ipi(1);
                    warn += 5 * cpu as u64;
                }
            }
            match unsafe { (*core::ptr::addr_of_mut!(PREP_OUT)).take().unwrap() } {
                Some(p) => p,
                None => {
                    queued = queue!(i);  // nothing speakable left of that sentence
                    continue;
                }
            }
        } else {
            let Q::Line(l, ref e, text) = q else { unreachable!() };
            let hb = 40 + (2 * l.nt + 3) / 4 * 4;
            let mut pn = *b"PHON0.BIN";
            pn[4] = b'0' + i as u8;
            let mut dn = *b"F0E0.BIN";
            dn[3] = b'0' + i as u8;
            let mut dfile = None;
            let as_bytes = |v: &[f32]| unsafe { core::slice::from_raw_parts(v.as_ptr() as *const u8, v.len() * 4) };
            let mut check = 0u64;
            let txt = text.map(|n| unsafe { core::slice::from_raw_parts(text_ptr as *const u8, n) });
            let f0_src = f0nets[l.cl].as_ref().unwrap().chain.src;
            let r = prep(&ctx, &l, g2p_check(&l, txt, false), &mut |st| {
                let c0 = k210::cycles();
                let small = &mut small[..TEXT_AT];
                match st {
                    // PhonemeNet -> /TTS/PHONn.BIN (f32 features [192][L], u32 durations [L])
                    Stage::Phon(feats, dur) => {
                        let f = dir.open_file_in_dir(core::str::from_utf8(&pn).unwrap(), Mode::ReadWriteCreateOrTruncate).expect("create PHON");
                        for c in 0..phon::DIM {
                            let row = &feats[c * phon::LP + 1..c * phon::LP + 1 + l.nt];
                            dumps_ok &= f.write(as_bytes(row)).is_ok();
                        }
                        dumps_ok &= f.write(unsafe { core::slice::from_raw_parts(dur.as_ptr() as *const u8, l.nt * 4) }).is_ok();
                    }
                    Stage::F0Map if l.f0_bytes > 0 => f0_diff = map_diff!(rd, e, small, hb, kpu::line_ptr(f0_src), l.f0_bytes),
                    // /TTS/F0En.BIN: raw, decoder_f0e, tuned
                    Stage::F0e(raw, f0e) => {
                        let f = dir.open_file_in_dir(core::str::from_utf8(&dn).unwrap(), Mode::ReadWriteCreateOrTruncate).expect("create F0E");
                        dumps_ok &= f.write(as_bytes(raw)).is_ok() && f.write(as_bytes(f0e)).is_ok();
                        dfile = Some(f);
                    }
                    Stage::DecMap if l.map_bytes > 0 => dec_diff = map_diff!(rd, e, small, hb + l.f0_bytes, kpu::line_ptr(dec_chain.src), l.map_bytes),
                    Stage::Tuned(f0e) => {
                        if let Some(f) = dfile.take() {
                            dumps_ok &= f.write(as_bytes(f0e)).is_ok();
                        }
                    }
                    _ => {}
                }
                check += k210::cycles() - c0;
            });
            cyc.check = check;
            r.expect("test line longer than the chains")
        };
        screen::tick();
        let waited = k210::cycles() - w0 - if pipelined { 0 } else { pr.total + cyc.check };
        let l = pr.hdr;
        cyc.g2p = pr.cyc.g2p;
        cyc.phon = pr.cyc.phon;
        cyc.maps = pr.cyc.maps;
        cyc.f0net = pr.cyc.f0net;
        cyc.pitch = pr.cyc.pitch;
        let mut nm_b = *b"LINE0.BIN";
        let nm = match q {
            Q::Line(..) => {
                nm_b[4] = b'0' + i as u8;
                core::str::from_utf8(&nm_b).unwrap()
            }
            Q::Stream(para) => {
                // what she is about to say (the text buffer holds it until the next sentence is read)
                if para {
                    println!();
                }
                let t = unsafe { core::slice::from_raw_parts((text_ptr + pr.text.0) as *const u8, pr.text.1) };
                println!("> {}  [g2p heap {} B]", core::str::from_utf8(g2p::display(t)).unwrap_or("?"), g2p::heap_used());
                let (tk, dr) = unsafe { (&(&*core::ptr::addr_of!(TOK))[..l.nt], &(&*core::ptr::addr_of!(DUR))[..l.nt]) };
                screen::prepare(g2p::display(t), tk, dr, para, voice, i);
                "streamed"
            }
        };
        // the decoder (while the ring plays the previous line's end), then the next line's preparation on hart 1
        let prep_h = unsafe { *core::ptr::addr_of!(PREP_H) };
        if TRACE && ctx.melody.is_some() {
            let tc = unsafe { &*core::ptr::addr_of!(TC) };
            print!("C {i}");
            for k in 0..l.nt {
                print!(" {}", tc[k]);
            }
            println!();
        }
        let dec_in = if TRACE { fnv_map(dec_chain.src, c_in, l.h, wid) } else { 0 };
        let k0 = k210::cycles();
        dec_chain.run(l.h);
        cyc.kpu = k210::cycles() - k0;
        let dec_out = if TRACE { fnv_map(dec_chain.dst, CH, l.h, wid) } else { 0 };
        let s0 = k210::cycles();
        source_frames(unsafe { &(&*core::ptr::addr_of!(F0E))[..3 * l.t] }, l.t);
        cyc.src = k210::cycles() - s0;
        queued = queue!(i + 1);
        if !OVERLAP {
            while !hart1_idle() {}
        }
        let mut dec = DecOut { dst: dec_chain.dst, h: l.h, w: wid, halo, zp, inv_scale: 1.0 / scale, inv_out, t: l.t, tag: [usize::MAX; 8] };
        let (mut on, mut cn) = (*b"OUT0.RAW", *b"S000.RAW");
        on[3] = b'0' + (i % 10) as u8;
        cn[1..4].copy_from_slice(&[b'0' + (i / 100 % 10) as u8, b'0' + (i / 10 % 10) as u8, b'0' + (i % 10) as u8]);
        let onm = core::str::from_utf8(if SAVE_OUT { &on } else { &cn }).unwrap();
        let file = (SAVE_OUT || i < capture).then(|| dir.open_file_in_dir(onm, Mode::ReadWriteCreateOrTruncate).expect("create OUT"));
        let mut write_ok = true;
        let under0 = audio::UNDERRUNS.load(Ordering::Relaxed);
        audio::begin_line();
        screen::start_line(audio::written());
        let len = render_line(&mut dec, dw, dwb, l.hop, l.sr, &mut cyc, &mut |s: &[i16]| match &file {
            Some(file) => {
                let b = unsafe { core::slice::from_raw_parts(s.as_ptr() as *const u8, s.len() * 2) };
                write_ok &= file.write(b).is_ok();
            }
            None => {
                audio::push(s);
                screen::tick();
            }
        });
        audio::end_line();
        if capture > 0 {
            screen::show_all();
        } else if glitch_next {
            // static over the voice change, the screen tearing with it
            let from = audio::written();
            screen::glitch(from, from + STATIC_SAMPLES);
            audio::push_static(STATIC_SAMPLES, STATIC_AMP, &mut rng);
            audio::end_line();
        }
        drop(file);
        if TRACE {
            let (f0f, vf) = unsafe { (&*core::ptr::addr_of!(F0F), &*core::ptr::addr_of!(VF)) };
            let src = fnv_s(&f0f[..2 * l.t - 1]) ^ fnv_s(&vf[..2 * l.t - 1]);
            let after = ai(|| fnv_map(dec_chain.dst, CH, l.h, wid));
            println!("H {i} {prep_h:08x?} in {dec_in:08x} out {dec_out:08x} src {src:08x} after {after:08x}");
        }
        let underruns = audio::UNDERRUNS.load(Ordering::Relaxed) - under0;
        let secs = len as f64 / l.sr as f64;
        let pct = |c: u64| c as f64 / cpu as f64 / secs * 100.0;
        let ms = |c: u64| c * 1000 / cpu as u64;
        let compute = cyc.g2p + cyc.phon + cyc.maps + cyc.f0net + cyc.pitch + cyc.kpu + cyc.src + cyc.up + cyc.proj + cyc.frames + cyc.ola;
        println!(
            "{nm} (preset {}): {secs:.2} s audio, {:.0}% of real time (without SD) = g2p {:.1}% + phon {:.1}% ({} tokens) + maps {:.1}% + f0net {:.1}% + pitch {:.1}% (TuneGRU {} ms) + kpu {:.1}% + src {:.1}% + up {:.1}% + proj {:.1}% + frames {:.1}% + ola {:.1}% | SD: load {:.1}%, {} {:.1}% -> {}{}",
            l.cl, pct(compute), pct(cyc.g2p), pct(cyc.phon), l.nt, pct(cyc.maps), pct(cyc.f0net), pct(cyc.pitch), ms(pr.tune), pct(cyc.kpu), pct(cyc.src), pct(cyc.up), pct(cyc.proj), pct(cyc.frames), pct(cyc.ola),
            pct(cyc.load), if SAVE_OUT { "write" } else { "speaker wait" }, pct(cyc.write),
            if SAVE_OUT || i < capture { onm } else if underruns == 0 { "speaker, no underruns" } else { "speaker, UNDERRUNS" },
            if write_ok && dumps_ok { "" } else { " (WRITE FAILED)" }
        );
        println!("  {}; prep {} ms ({}; melody {} ms), waited {} ms for it, decoder {} ms", pr.g2p_note, ms(pr.total),
                 if pipelined { "hart 1, during the previous line" } else { "inline" }, ms(pr.melody), ms(waited), ms(cyc.kpu));
        if !pipelined && l.f0_bytes + l.map_bytes > 0 {
            println!("  maps built on the device vs the host's: F0Net {f0_diff} / {} bytes differ, decoder {dec_diff} / {} (check + dumps {} ms)",
                     l.f0_bytes, l.map_bytes, ms(cyc.check));
        }
        i += 1;
        if capture > 0 && i == capture {
            println!("captured {capture} pieces");
            break;
        }
    }
    audio::drain();
    println!("underruns {}", audio::UNDERRUNS.load(Ordering::Relaxed));
    println!("stack used {} / {} bytes, guards intact {} / {}", k210_rt::stack_used(0), k210_rt::stack_used(1),
             k210_rt::stack_guard_intact(0), k210_rt::stack_guard_intact(1));
    println!("ttsrun done");
    k210::idle()
}

#[no_mangle]
fn trap_handler(mcause: usize, mepc: usize, mtval: usize) -> ! {
    println!("TRAP hart {} mcause {mcause:#x} mepc {mepc:#x} mtval {mtval:#x}", k210_rt::hart_id());
    k210::idle()
}

#[panic_handler]
fn panic(info: &core::panic::PanicInfo) -> ! {
    println!("PANIC {info}");
    k210::idle()
}
