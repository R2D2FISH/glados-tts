//! The KPU input maps built on the device from PhonemeNet's output, shared by ttsrun and pitchsim: durations -> frames
//! (data.student_frames), the 4 position channels (model.position_channels), and kpu.fold_time + quantization straight
//! into a map image (kpu.pack's layout, padding bytes zero). Ports of glados-tts code, f32 / f64 where the host is.

use crate::pitch::quant_in;
use k210::kpu;

const TEACHER_SR: f64 = 24000.0;
const TEACHER_DUR_HOP: f64 = 600.0;
const SPACE_TOKEN: u16 = 16; // ' '; 1..15 are punctuation
pub const POS_CH: usize = 4;

/// Durations (teacher hops) -> student frames per token (`nf`) and each frame's token (`ph`); returns T.
pub fn frames(dur: &[u32], sr: usize, hop: usize, nf: &mut [u32], ph: &mut [u16]) -> usize {
    let ratio = (TEACHER_DUR_HOP / TEACHER_SR) / (hop as f64 / sr as f64);
    let (mut cum, mut prev, mut t) = (0u64, 0i64, 0usize);
    for (k, &d) in dur.iter().enumerate() {
        cum += d as u64;
        let edge = libm::rint(cum as f64 * ratio) as i64; // np.round: ties to even
        let n = (edge - prev).max(0) as usize;
        prev = edge;
        nf[k] = n as u32;
        assert!(t + n <= ph.len(), "line too long");
        ph[t..t + n].fill(k as u16);
        t += n;
    }
    t
}

/// kpu.fold_rows
pub fn fold_rows(t: usize, w: usize, halo: usize) -> usize {
    let s = w - 2 * halo;
    4.max(1 + if t > w { (t - w).div_ceil(s) } else { 0 })
}

/// model.position_channels -> pos [POS_CH][t]: position in the phoneme, log phoneme length / 3, position in the word
/// and in the phrase (words split on spaces and punctuation, phrases on punctuation; a separator closes its segment).
pub fn pos_channels(tok: &[u16], nf: &[u32], ph: &[u16], t: usize, pos: &mut [f32]) {
    let l = tok.len();
    let mut start = [0f32; crate::phon::MAX_TOK];
    let mut acc = 0u32;
    for k in 0..l {
        start[k] = acc as f32;
        acc += nf[k];
    }
    for i in 0..t {
        let k = ph[i] as usize;
        let f = nf[k] as f32;
        pos[i] = ((i as f32 - start[k] + 0.5) / f).clamp(0.0, 1.0);
        pos[t + i] = libm::logf(f) / 3.0;
    }
    let mut seg = [0u16; crate::phon::MAX_TOK];
    let (mut first, mut last) = ([0f32; crate::phon::MAX_TOK + 1], [0f32; crate::phon::MAX_TOK + 1]);
    for (c, punct_only) in [(2, false), (3, true)] {
        let mut n = 0u16;
        for k in 0..l {
            let sep = tok[k] >= 1 && if punct_only { tok[k] < SPACE_TOKEN } else { tok[k] <= SPACE_TOKEN };
            seg[k] = n; // separators before k
            n += sep as u16;
        }
        first[..=l].fill(f32::INFINITY);
        last[..=l].fill(f32::NEG_INFINITY);
        for i in 0..t {
            let g = seg[ph[i] as usize] as usize;
            first[g] = first[g].min(i as f32);
            last[g] = last[g].max(i as f32);
        }
        for i in 0..t {
            let g = seg[ph[i] as usize] as usize;
            pos[c * t + i] = ((i as f32 - first[g] + 0.5) / (last[g] - first[g] + 1.0)).clamp(0.0, 1.0);
        }
    }
}

/// kpu.fold_time + quantization into a map image at `base` ([c, h, w], kpu.pack's layout): frame y * S + x at row y,
/// column x, S = w - 2 halo; frames from t on are 0 (the zero point). `val(ch, frame)` gives the f32 inputs.
pub fn fill(base: *mut u8, c: usize, h: usize, w: usize, halo: usize, t: usize, val: impl Fn(usize, usize) -> f32,
            in_scale: &[f32], iq_scale: f32, iq_zp: u32) {
    let s = w - 2 * halo;
    let n = kpu::map_lines(c, h, w) * 64;
    for k in (0..n).step_by(8) {
        unsafe { (base.add(k) as *mut u64).write_volatile(0) };
    }
    for ch in 0..c {
        let zq = quant_in(0.0, in_scale[ch], iq_scale, iq_zp);
        for y in 0..h {
            for x in 0..w {
                let i = y * s + x;
                let q = if i < t { quant_in(val(ch, i), in_scale[ch], iq_scale, iq_zp) } else { zq };
                unsafe { base.add(kpu::offset(ch, y, x, h, w)).write_volatile(q) };
            }
        }
    }
}
