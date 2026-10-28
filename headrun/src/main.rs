//! The TTS student's spectral head on the board, checked against PyTorch: glados-tts tools/k210/head_export.py writes
//! the head weights and test lines to /HEAD on the SD card (decoder features, F0 input, noise phases, reference audio);
//! this renders each line exactly as tools/k210/head_ref.py does (the port target) and writes /HEAD/OUTn.RAW (int16)
//! for `head_ref.py EXPORT_DIR PULLED_DIR` to compare. Per line: harmonic source (f64 phase, as harmonic_source), then in
//! chunks of 8 head frames the x2 frame up-sampling + depthwise 3-tap, the 384 -> 4 x 257 projection split over both
//! harts (2 rows x 8 frames kernel), and per frame the reflect-padded source STFT, the HN glue, irfft and overlap-add,
//! divided by the summed squared window. Build for the lp64f target (README): the K210 FPU doesn't NaN-box.
#![no_std]
#![no_main]

use core::sync::atomic::{AtomicU32, Ordering};
use embedded_sdmmc::{Mode, VolumeIdx};
use k210::{println, sysctl};
use k210_rt as _;
use libm::{cosf, expf, sinf, sqrtf};

const NFFT: usize = 512;
const HALF: usize = NFFT / 2;
const BINS: usize = 257;
const CH: usize = 384;
const OUT: usize = 4 * BINS;
const SPLIT: usize = OUT / 2 / 2 * 2; // hart 0 rows 0..SPLIT, hart 1 SPLIT..OUT (even counts)
const FB: usize = 8; // head frames per projection pass
const SD_DIR: &str = "HEAD";

#[repr(C, align(64))]
struct Bytes<const N: usize>([u8; N]);
static mut HEADW: Bytes<{ 1600 << 10 }> = Bytes([0; 1600 << 10]);
static mut LINE: Bytes<{ 2400 << 10 }> = Bytes([0; 2400 << 10]);
const MAX_L: usize = 150_000;
static mut SRC: [f32; MAX_L] = [0.0; MAX_L]; // harmonic source e[n]
static mut ACC: [f32; MAX_L + NFFT] = [0.0; MAX_L + NFFT]; // overlap-add, centre-padded
static mut PCM: [i16; MAX_L] = [0; MAX_L];
static mut XT: [[f32; FB]; CH] = [[0.0; FB]; CH]; // the chunk's head inputs, interleaved by frame
static mut HD: [[f32; FB]; OUT] = [[0.0; FB]; OUT]; // projection outputs

fn f32s(b: &[u8], off: usize, n: usize) -> &[f32] {
    assert!(off % 4 == 0 && off + 4 * n <= b.len());
    unsafe { core::slice::from_raw_parts(b.as_ptr().add(off) as *const f32, n) }
}
fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}

#[inline(always)]
fn fma(a: f32, b: f32, c: f32) -> f32 {
    let r: f32;
    unsafe { core::arch::asm!("fmadd.s {0}, {1}, {2}, {3}", out(freg) r, in(freg) a, in(freg) b, in(freg) c, options(pure, nomem, nostack)) };
    r
}

// ---- projection: 2 rows x 8 frames of named accumulators (headbench: 6.3 cycles/MAC, stable across builds) ----
struct Weights {
    w: &'static [f32], // [OUT][CH]
    b: &'static [f32], // [OUT]
}
static mut WEIGHTS: Option<Weights> = None;

#[inline(never)]
fn proj_rows(o0: usize, o1: usize) {
    let wt = unsafe { (*core::ptr::addr_of!(WEIGHTS)).as_ref().unwrap() };
    let (w, bias) = (wt.w, wt.b);
    let xt = unsafe { &*core::ptr::addr_of!(XT) };
    let out = unsafe { &mut *core::ptr::addr_of_mut!(HD) };
    let mut o = o0;
    while o < o1 {
        let (r0, r1) = (&w[o * CH..o * CH + CH], &w[(o + 1) * CH..(o + 1) * CH + CH]);
        let (mut a0, mut a1, mut a2, mut a3, mut a4, mut a5, mut a6, mut a7) = (0f32, 0f32, 0f32, 0f32, 0f32, 0f32, 0f32, 0f32);
        let (mut b0, mut b1, mut b2, mut b3, mut b4, mut b5, mut b6, mut b7) = (0f32, 0f32, 0f32, 0f32, 0f32, 0f32, 0f32, 0f32);
        for c in 0..CH {
            let (w0, w1) = (r0[c], r1[c]);
            let x = &xt[c];
            a0 = fma(w0, x[0], a0); b0 = fma(w1, x[0], b0);
            a1 = fma(w0, x[1], a1); b1 = fma(w1, x[1], b1);
            a2 = fma(w0, x[2], a2); b2 = fma(w1, x[2], b2);
            a3 = fma(w0, x[3], a3); b3 = fma(w1, x[3], b3);
            a4 = fma(w0, x[4], a4); b4 = fma(w1, x[4], b4);
            a5 = fma(w0, x[5], a5); b5 = fma(w1, x[5], b5);
            a6 = fma(w0, x[6], a6); b6 = fma(w1, x[6], b6);
            a7 = fma(w0, x[7], a7); b7 = fma(w1, x[7], b7);
        }
        let (c0, c1) = (bias[o], bias[o + 1]);
        out[o] = [a0 + c0, a1 + c0, a2 + c0, a3 + c0, a4 + c0, a5 + c0, a6 + c0, a7 + c0];
        out[o + 1] = [b0 + c1, b1 + c1, b2 + c1, b3 + c1, b4 + c1, b5 + c1, b6 + c1, b7 + c1];
        o += 2;
    }
}

static GO: AtomicU32 = AtomicU32::new(0);
static DONE: AtomicU32 = AtomicU32::new(0);

fn hart1() -> ! {
    let mut seen = 0;
    loop {
        let g = GO.load(Ordering::Acquire);
        if g != seen {
            seen = g;
            proj_rows(SPLIT, OUT);
            DONE.store(g, Ordering::Release);
        }
    }
}

fn proj_both_harts() {
    let g = GO.load(Ordering::Relaxed) + 1;
    GO.store(g, Ordering::Release);
    proj_rows(0, SPLIT);
    while DONE.load(Ordering::Acquire) != g {}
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

// ---- one line ----
struct Line<'a> {
    t: usize,
    hop: usize,
    sr: usize,
    feats: &'a [f32], // [T][CH]
    f0e: &'a [f32],   // [3][T]
    ph: &'a [f32],    // [T2][BINS]
    reference: &'a [u8],
}

fn parse_line(b: &[u8]) -> Line<'_> {
    assert_eq!(u32_at(b, 0), 0x454E494C, "LINE magic");
    let (t, hop, sr) = (u32_at(b, 4), u32_at(b, 8), u32_at(b, 12));
    let t2 = 2 * (t - 1) + 1;
    let mut o = 16;
    let feats = f32s(b, o, t * CH); o += t * CH * 4;
    let f0e = f32s(b, o, 3 * t); o += 3 * t * 4;
    let ph = f32s(b, o, t2 * BINS); o += t2 * BINS * 4;
    Line { t, hop, sr, feats, f0e, ph, reference: &b[o..o + (t - 1) * hop * 2] }
}

#[derive(Default)]
struct Cyc {
    src: u64,
    up: u64,
    proj: u64,
    stft: u64,
    glue: u64,
    istft: u64,
}

/// up_frames for a [T][C] sequence at head frame t (x2: centres kept, midpoints the mean), element c.
#[inline(always)]
fn up_at(x: &[f32], stride: usize, t_dec: usize, t: usize, c: usize) -> f32 {
    let i0 = (t / 2).min(t_dec - 2);
    let a = if t / 2 > t_dec - 2 { 1.0 } else if t % 2 == 1 { 0.5 } else { 0.0 };
    (1.0 - a) * x[i0 * stride + c] + a * x[(i0 + 1) * stride + c]
}

fn render(fft: &Fft, win: &[f32; NFFT], dw: &[f32], dwb: &[f32], ln: &Line, cyc: &mut Cyc) -> usize {
    let (t_dec, hop, sr) = (ln.t, ln.hop, ln.sr as f64);
    let t2 = 2 * (t_dec - 1) + 1;
    let h2 = hop / 2;
    let len = (t_dec - 1) * hop;
    assert!(len <= MAX_L);
    let src = unsafe { &mut *core::ptr::addr_of_mut!(SRC) };
    let acc = unsafe { &mut *core::ptr::addr_of_mut!(ACC) };
    // harmonic source in f64: per-sample F0 / voicing linear between head-frame centres, phase cumsum mod 2 pi
    let c0 = k210::cycles();
    let f0up = |t: usize, k: usize| up_at(&ln.f0e[k * t_dec..(k + 1) * t_dec], 1, t_dec, t, 0); // f0e is [3][T]
    let n_src = (t2 - 1) * h2 + 1;
    let scale = (t2 - 1) as f64 / (n_src - 1) as f64;
    let mut cum = 0.0f64;
    let two_pi = 2.0 * core::f64::consts::PI;
    for n in 0..len {
        let tp = n as f64 * scale;
        let i0 = (tp as usize).min(t2 - 2);
        let a = tp - i0 as f64;
        let (l0, l1) = (f0up(i0, 0) as f64, f0up(i0 + 1, 0) as f64);
        let (v0, v1) = (f0up(i0, 1) as f64, f0up(i0 + 1, 1) as f64);
        let f0 = (1.0 - a) * libm::exp(l0).max(50.0) + a * libm::exp(l1).max(50.0);
        let v = (1.0 - a) / (1.0 + libm::exp(-v0)) + a / (1.0 + libm::exp(-v1));
        cum += two_pi * f0 / sr;
        let phi = cum - two_pi * libm::floor(cum / two_pi);
        let k = libm::floor(0.95 * sr / 2.0 / f0).max(1.0);
        let den = libm::sin(phi / 2.0);
        let e = if den.abs() > 1e-6 { libm::sin(k * phi / 2.0) * libm::sin((k + 1.0) * phi / 2.0) / den } else { 0.0 };
        src[n] = (e * v) as f32;
    }
    for v in acc[..len + NFFT].iter_mut() {
        *v = 0.0;
    }
    let c1 = k210::cycles();
    cyc.src += c1 - c0;
    let xt = unsafe { &mut *core::ptr::addr_of_mut!(XT) };
    let hd = unsafe { &*core::ptr::addr_of!(HD) };
    let mut t0 = 0;
    while t0 < t2 {
        let nf = FB.min(t2 - t0);
        // head inputs: up-sampled features, depthwise 3-tap with zero padding (head_ref order: ((a + b) + c) + bias)
        let ca = k210::cycles();
        for f in 0..FB {
            let t = t0 + f;
            for c in 0..CH {
                xt[c][f] = if f < nf {
                    let um = if t >= 1 { up_at(ln.feats, CH, t_dec, t - 1, c) } else { 0.0 };
                    let u0 = up_at(ln.feats, CH, t_dec, t, c);
                    let up = if t + 1 < t2 { up_at(ln.feats, CH, t_dec, t + 1, c) } else { 0.0 };
                    um * dw[c * 3] + u0 * dw[c * 3 + 1] + up * dw[c * 3 + 2] + dwb[c]
                } else {
                    0.0
                };
            }
        }
        let cb = k210::cycles();
        proj_both_harts();
        let cc = k210::cycles();
        cyc.up += cb - ca;
        cyc.proj += cc - cb;
        for f in 0..nf {
            let t = t0 + f;
            let s0 = k210::cycles();
            // source frame centred on t * h2, reflect-padded at both ends
            let mut fr = [0.0f32; NFFT];
            for (k, v) in fr.iter_mut().enumerate() {
                let j = (t * h2 + k) as isize - HALF as isize;
                let j = if j < 0 { -j } else if j >= len as isize { 2 * (len as isize - 1) - j } else { j } as usize;
                *v = src[j] * win[k];
            }
            let (mut sr_, mut si) = ([0.0f32; BINS], [0.0f32; BINS]);
            fft.rfft(&fr, &mut sr_, &mut si);
            let s1 = k210::cycles();
            let ph = &ln.ph[t * BINS..(t + 1) * BINS];
            let (mut yr, mut yi) = ([0.0f32; BINS], [0.0f32; BINS]);
            for b in 0..BINS {
                let m = expf(hd[b][f].min(8.0));
                let (cr, ci) = (hd[BINS + b][f], hd[2 * BINS + b][f]);
                let nrm = sqrtf(cr * cr + ci * ci).max(1e-6);
                let a = 1.0 / (1.0 + expf(-hd[3 * BINS + b][f]));
                let mag = sqrtf(sr_[b] * sr_[b] + si[b] * si[b]);
                let hh = ((1.0 - a) * (mag / (mag + 1.0))).clamp(1e-4, 1.0 - 1e-4);
                let (sh, sn) = (sqrtf(hh), sqrtf(1.0 - hh));
                let inv = 1.0 / mag.max(1e-6);
                let (pr, pi) = (sr_[b] * inv, si[b] * inv);
                let (rr, ri) = (cr / nrm, ci / nrm);
                let (hr, hi) = (rr * pr - ri * pi, rr * pi + ri * pr);
                yr[b] = m * (sh * hr + sn * cosf(ph[b]));
                yi[b] = m * (sh * hi + sn * sinf(ph[b]));
            }
            let s2 = k210::cycles();
            let mut y = [0.0f32; NFFT];
            fft.irfft(&yr, &yi, &mut y);
            let a = &mut acc[t * h2..t * h2 + NFFT];
            for n in 0..NFFT {
                a[n] += y[n] * win[n];
            }
            let s3 = k210::cycles();
            cyc.stft += s1 - s0;
            cyc.glue += s2 - s1;
            cyc.istft += s3 - s2;
        }
        t0 += FB;
    }
    // divide by the summed squared window (exact at the edges), drop the centre padding, int16 as torch
    let c2 = k210::cycles();
    let pcm = unsafe { &mut *core::ptr::addr_of_mut!(PCM) };
    for n in 0..len {
        let p = n + HALF; // index into the centre-padded accumulator
        let mut env = 0.0f32;
        let tlo = if p + 1 > NFFT { (p + 1 - NFFT + h2 - 1) / h2 } else { 0 };
        let thi = (p / h2).min(t2 - 1);
        for t in tlo..=thi {
            let w = win[p - t * h2];
            env += w * w;
        }
        let y = if env > 1e-11 { acc[p] / env } else { acc[p] };
        pcm[n] = libm::roundf(y.clamp(-1.0, 1.0) * 32767.0) as i16;
    }
    cyc.istft += k210::cycles() - c2;
    len
}

fn snr_vs_reference(pcm: &[i16], reference: &[u8]) -> f64 {
    let (mut s, mut e) = (0.0f64, 0.0f64);
    for (i, &p) in pcm.iter().enumerate() {
        let r = i16::from_le_bytes([reference[2 * i], reference[2 * i + 1]]) as f64;
        s += r * r;
        e += (r - p as f64) * (r - p as f64);
    }
    10.0 * libm::log10(s / e.max(1e-9))
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    let hz = sysctl::cpu_hz();
    println!("\nheadrun: spectral head on the board vs PyTorch, cpu {} MHz", hz / 1_000_000);
    k210_rt::start_hart1(hart1);
    let (vm, _) = match dock::sd() {
        Ok(v) => v,
        Err(e) => {
            println!("SD init failed: {e:?}");
            k210::idle()
        }
    };
    let vol = vm.open_volume(VolumeIdx(0)).expect("volume");
    let root = vol.open_root_dir().expect("root");
    let dir = root.open_dir(SD_DIR).expect("/HEAD (push it with sdsync)");
    let mut rd = dock::sd::FastReader::new(&vm).expect("fast reader");
    let hw = unsafe { &mut (*core::ptr::addr_of_mut!(HEADW)).0 };
    let e = dir.find_directory_entry("HEADW.BIN").expect("HEADW.BIN");
    let n = rd.read(&e, 0, &mut hw[..e.size as usize]).expect("read HEADW");
    let hw = &hw[..n];
    assert_eq!(u32_at(hw, 0), 0x44414548, "HEAD magic");
    let (ch, bins, up) = (u32_at(hw, 4), u32_at(hw, 8), u32_at(hw, 12));
    assert!(ch == CH && bins == BINS && up == 2, "built for ch {CH}, bins {BINS}, up 2");
    let dw = f32s(hw, 16, CH * 3);
    let dwb = f32s(hw, 16 + CH * 12, CH);
    let wo = 16 + CH * 16;
    unsafe { *core::ptr::addr_of_mut!(WEIGHTS) = Some(Weights { w: f32s(hw, wo, OUT * CH), b: f32s(hw, wo + OUT * CH * 4, OUT) }) };
    println!("HEADW.BIN: {n} bytes");
    let fft = Fft::new();
    let mut win = [0.0f32; NFFT];
    for (k, w) in win.iter_mut().enumerate() {
        *w = (0.5 - 0.5 * libm::cos(2.0 * core::f64::consts::PI * k as f64 / NFFT as f64)) as f32;
    }
    let mut name = *b"LINE0.BIN";
    for i in 0..10u8 {
        name[4] = b'0' + i;
        let nm = core::str::from_utf8(&name).unwrap();
        let Ok(e) = dir.find_directory_entry(nm) else { break };
        let lb = unsafe { &mut (*core::ptr::addr_of_mut!(LINE)).0 };
        let n = rd.read(&e, 0, &mut lb[..e.size as usize]).expect("read LINE");
        let ln = parse_line(&lb[..n]);
        let mut cyc = Cyc::default();
        let c0 = k210::cycles();
        let len = render(&fft, &win, dw, dwb, &ln, &mut cyc);
        let total = k210::cycles() - c0;
        let pcm: &[i16] = unsafe { &(&*core::ptr::addr_of!(PCM))[..len] };
        let snr = snr_vs_reference(pcm, ln.reference);
        let secs = len as f64 / ln.sr as f64;
        let pct = |c: u64| c as f64 / hz as f64 / secs * 100.0;
        println!(
            "{nm}: {:.2} s audio, SNR vs PyTorch {snr:.1} dB | {:.0}% of real time (hart 0 wall) = src {:.0}% (f64, unoptimised) + up {:.1}% + proj {:.1}% (both harts) + stft {:.1}% + glue {:.1}% + istft {:.1}%",
            secs, pct(total), pct(cyc.src), pct(cyc.up), pct(cyc.proj), pct(cyc.stft), pct(cyc.glue), pct(cyc.istft)
        );
        let mut on = *b"OUT0.RAW";
        on[3] = b'0' + i;
        let bytes = unsafe { core::slice::from_raw_parts(pcm.as_ptr() as *const u8, len * 2) };
        match dir.open_file_in_dir(core::str::from_utf8(&on).unwrap(), Mode::ReadWriteCreateOrTruncate) {
            Ok(f) => {
                let ok = f.write(bytes).is_ok();
                drop(f);
                println!("  wrote /{SD_DIR}/{} ({} bytes{})", core::str::from_utf8(&on).unwrap(), bytes.len(), if ok { "" } else { ", WRITE FAILED" });
            }
            Err(e) => println!("  could not create OUT file: {e:?}"),
        }
    }
    println!("headrun done");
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
