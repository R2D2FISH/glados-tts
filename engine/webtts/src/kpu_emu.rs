//! The KPU in software: runs our own 12-word layer encoding (glados-tts tools/k210/kpu.py `encode`) over the AI SRAM
//! image, with kpu.simulate's integer arithmetic (nncase 0.2's k210 kernels, the board's activation-segment rule), so
//! the board's DEC.KPN / F0Pc.KPN give the board's u8 maps.
use k210::kpu;

fn sext(v: u64, bits: u32) -> i64 {
    ((v << (64 - bits)) as i64) >> (64 - bits)
}

fn u64_at(b: &[u8], o: usize) -> u64 {
    u64::from_le_bytes(b[o..o + 8].try_into().unwrap())
}

/// kpu._banker_shift: round half to even on the magnitude bits, with nncase's sign quirk.
#[inline(always)]
fn banker_shift(v: i64, s: u32) -> i64 {
    if s == 0 {
        return v;
    }
    let integral = v >> s;
    let frac = v & ((1i64 << s) - 1);
    let sign = if v < 0 { -1 } else { 1 };
    let half = 1i64 << (s - 1);
    if frac < half {
        integral
    } else if frac > half {
        integral + sign
    } else if integral & 1 != 0 {
        integral + sign
    } else {
        integral
    }
}

/// Scratch reused across layers (the decoder runs 33 per line).
#[derive(Default)]
pub struct Scratch {
    x: Vec<u8>,    // input map, [c_in][(h + 2p) * (w + 2p)], padded with pad_value
    val: Vec<i32>, // one output channel's raw sums
    sx: Vec<i32>,  // window sums of the input (all channels: dense; this channel: depthwise)
    out: Vec<u8>,  // [c_out][h * w]
    blk: Vec<i32>, // dense 1x1: OB output channels' raw sums
}

/// Raw sums of a dense 1x1 layer for 4 output channels: out[j][p] = sum_ic w4[ic][j] * x[ic][p] (x: [c_in][n] u8).
/// wasm32: 16 positions x 4 channels held in registers across all input channels, u8 x u8 products as u16 x u16 -> u32
/// extended multiplies (exact: the sums stay below 2^31).
#[cfg(target_arch = "wasm32")]
#[inline(never)]
fn dense4(x: &[u8], n: usize, w4: &[[u8; 4]], out: &mut [i32]) {
    use core::arch::wasm32::*;
    let c_in = w4.len();
    let n16 = n / 16 * 16;
    let ws: Vec<[v128; 4]> = w4.iter().map(|w| core::array::from_fn(|j| u16x8_splat(w[j] as u16))).collect();
    let mut p = 0;
    while p < n16 {
        let mut acc = [[u32x4_splat(0); 4]; 4];
        for ic in 0..c_in {
            let xv = unsafe { v128_load(x.as_ptr().add(ic * n + p) as *const v128) };
            let (xl, xh) = (u16x8_extend_low_u8x16(xv), u16x8_extend_high_u8x16(xv));
            for j in 0..4 {
                let wj = ws[ic][j];
                acc[j][0] = i32x4_add(acc[j][0], u32x4_extmul_low_u16x8(xl, wj));
                acc[j][1] = i32x4_add(acc[j][1], u32x4_extmul_high_u16x8(xl, wj));
                acc[j][2] = i32x4_add(acc[j][2], u32x4_extmul_low_u16x8(xh, wj));
                acc[j][3] = i32x4_add(acc[j][3], u32x4_extmul_high_u16x8(xh, wj));
            }
        }
        for j in 0..4 {
            for (k, v) in acc[j].iter().enumerate() {
                unsafe { v128_store(out.as_mut_ptr().add(j * n + p + 4 * k) as *mut v128, *v) };
            }
        }
        p += 16;
    }
    dense4_scalar(x, n, w4, out, n16);
}

#[cfg(not(target_arch = "wasm32"))]
fn dense4(x: &[u8], n: usize, w4: &[[u8; 4]], out: &mut [i32]) {
    dense4_scalar(x, n, w4, out, 0);
}

/// dense4 for positions p0..n.
fn dense4_scalar(x: &[u8], n: usize, w4: &[[u8; 4]], out: &mut [i32], p0: usize) {
    for j in 0..4 {
        out[j * n + p0..(j + 1) * n].fill(0);
    }
    for (ic, w) in w4.iter().enumerate() {
        let xr = &x[ic * n + p0..(ic + 1) * n];
        for j in 0..4 {
            let wv = w[j] as i32;
            for (o, &xv) in out[j * n + p0..(j + 1) * n].iter_mut().zip(xr) {
                *o += wv * xv as i32;
            }
        }
    }
}

/// One layer: the input map at `src` lines -> the output map at `dst` (read whole first, so they may overlap).
pub fn run_layer(words: &[u64; 12], blob: &[u8], s: &mut Scratch) {
    let depthwise = (words[0] >> 3) & 1 == 1;
    let (src, dst) = ((words[1] & 0xffff_ffff) as usize, (words[1] >> 32) as usize);
    let c_in = ((words[2] & 0x3ff) + 1) as usize;
    let c_out = (((words[2] >> 32) & 0x3ff) + 1) as usize;
    let w = ((words[3] & 0x3ff) + 1) as usize;
    let h = (((words[3] >> 10) & 0x1ff) + 1) as usize;
    let k = if words[4] & 1 == 1 { 3 } else { 1 };
    let pad_value = ((words[4] >> 24) & 0xff) as u8;
    let bn_off = (words[4] >> 32) as usize;
    let w_off = (words[5] >> 32) as usize;
    let act_off = (words[7] >> 32) as usize;
    let shr_w = (words[9] & 0xf) as u32;
    let shr_x = ((words[9] >> 4) & 0xf) as u32;
    let arg_w = sext((words[9] >> 8) & 0xff_ffff, 24);
    let arg_x = sext((words[9] >> 32) & 0xff_ffff, 24);
    let arg_add = sext(words[10] & ((1 << 40) - 1), 40);
    let p = k / 2;
    let (hp, wp) = (h + 2 * p, w + 2 * p);
    let n = h * w;
    // input, padded
    let base = kpu::line_ptr(src);
    s.x.clear();
    s.x.resize(c_in * hp * wp, pad_value);
    for c in 0..c_in {
        for y in 0..h {
            // a map row is contiguous in every layout
            let row = unsafe { core::slice::from_raw_parts(base.add(kpu::offset(c, y, 0, h, w)), w) };
            let o = c * hp * wp + (y + p) * wp + p;
            s.x[o..o + w].copy_from_slice(row);
        }
    }
    // the activation table: 16 x (start_x, mul, shift, bias)
    let mut act = [(0i64, 0i64, 0u32, 0i64); 16];
    for (i, a) in act.iter_mut().enumerate() {
        let q = u64_at(blob, act_off + 8 * i);
        *a = (sext((q >> 24) & ((1 << 36) - 1), 36), sext((q >> 8) & 0xffff, 16), (q & 0xff) as u32, blob[act_off + 128 + i] as i64);
    }
    let wts = &blob[w_off..];
    let g_ic = if depthwise { 1 } else { c_in } as i64;
    s.val.resize(n, 0);
    s.sx.resize(n, 0);
    s.out.resize(c_out * n, 0);
    // sum over the k x k window of one padded channel into sx (added, or set): separable, rows then columns
    let mut rows = vec![0i32; hp * w];
    let mut win_sum = |x: &[u8], sx: &mut [i32], add: bool| {
        if k == 1 {
            if add {
                for (o, &v) in sx.iter_mut().zip(x) {
                    *o += v as i32;
                }
            } else {
                for (o, &v) in sx.iter_mut().zip(x) {
                    *o = v as i32;
                }
            }
            return;
        }
        for y in 0..hp {
            let r = &x[y * wp..(y + 1) * wp];
            for xx in 0..w {
                rows[y * w + xx] = r[xx] as i32 + r[xx + 1] as i32 + r[xx + 2] as i32;
            }
        }
        for y in 0..h {
            for xx in 0..w {
                let t = rows[y * w + xx] + rows[(y + 1) * w + xx] + rows[(y + 2) * w + xx];
                let o = y * w + xx;
                sx[o] = if add { sx[o] + t } else { t };
            }
        }
    };
    if !depthwise {
        for c in 0..c_in {
            win_sum(&s.x[c * hp * wp..(c + 1) * hp * wp], &mut s.sx, c > 0);
        }
    }
    let starts: [i64; 15] = core::array::from_fn(|j| act[j + 1].0);
    // dense 1x1 (most of the decoder's work): the raw sums for OB output channels per pass over the input
    const OB: usize = 8; // a multiple of dense4's 4
    let dense1 = !depthwise && k == 1;
    if dense1 {
        s.blk.resize(OB * n, 0);
    }
    for oc in 0..c_out {
        if dense1 && oc % OB == 0 {
            let nb = OB.min(c_out - oc);
            let blk = &mut s.blk[..OB * n];
            for q in (0..nb).step_by(4) {
                // 4 output channels' weights by input channel (rows past c_out: zero)
                let mut w4 = vec![[0u8; 4]; c_in];
                for (ic, wr) in w4.iter_mut().enumerate() {
                    for j in 0..4.min(nb - q) {
                        wr[j] = wts[(oc + q + j) * c_in + ic];
                    }
                }
                dense4(&s.x[..c_in * n], n, &w4, &mut blk[q * n..(q + 4) * n]);
            }
        }
        let wo = if depthwise { &wts[oc * k * k..(oc + 1) * k * k] } else { &wts[oc * c_in * k * k..(oc + 1) * c_in * k * k] };
        let sum_w: i64 = wo.iter().map(|&v| v as i64).sum();
        s.val.fill(0);
        let ics = if dense1 { 0..0 } else if depthwise { oc..oc + 1 } else { 0..c_in };
        if dense1 {
            let j = oc % OB;
            s.val.copy_from_slice(&s.blk[j * n..(j + 1) * n]);
        }
        for (j, ic) in ics.enumerate() {
            let xc = &s.x[ic * hp * wp..(ic + 1) * hp * wp];
            for ky in 0..k {
                for kx in 0..k {
                    let wv = wo[(j * k + ky) * k + kx] as i32;
                    if wv == 0 {
                        continue;
                    }
                    for y in 0..h {
                        let row = &xc[(y + ky) * wp + kx..(y + ky) * wp + kx + w];
                        let out = &mut s.val[y * w..(y + 1) * w];
                        for (o, &xv) in out.iter_mut().zip(row) {
                            *o += wv * xv as i32;
                        }
                    }
                }
            }
        }
        if depthwise {
            win_sum(&s.x[oc * hp * wp..(oc + 1) * hp * wp], &mut s.sx, false);
        }
        let q = u64_at(blob, bn_off + 8 * oc);
        let (bn_mul, bn_add, bn_shift) = (sext(q & 0xff_ffff, 24), sext((q >> 24) & 0xffff_ffff, 32), ((q >> 56) & 0xf) as u32);
        let wterm = (arg_w * sum_w) >> shr_w;
        let out = &mut s.out[oc * n..(oc + 1) * n];
        for i in 0..n {
            let acc = s.val[i] as i64 + ((arg_x * s.sx[i] as i64) >> shr_x) + wterm + arg_add * g_ic;
            let v = ((acc * bn_mul) >> bn_shift) + bn_add;
            // the highest segment whose start_x <= v (segment 0 below the first; the starts ascend)
            let seg = starts.partition_point(|&st| st <= v);
            let (st, mul, sh, bias) = act[seg];
            out[i] = (banker_shift((v - st) * mul, sh) + bias).clamp(0, 255) as u8;
        }
    }
    let ob = kpu::line_ptr(dst);
    for c in 0..c_out {
        for y in 0..h {
            let row = unsafe { core::slice::from_raw_parts_mut(ob.add(kpu::offset(c, y, 0, h, w)), w) };
            row.copy_from_slice(&s.out[c * n + y * w..c * n + (y + 1) * w]);
        }
    }
}

/// A chain from a KPN2 file: header + layer words + blob (the board's load_chain!).
pub struct Chain {
    pub layers: Vec<[u64; 12]>,
    pub blob: Vec<u8>,
    pub src: usize,
    pub dst: usize,
    pub c_in: usize,
    pub c_out: usize,
    pub h_max: usize,
    pub w: usize,
}

impl Chain {
    pub fn parse(b: &[u8]) -> Chain {
        assert_eq!(&b[..4], b"KPN2");
        let f = |i: usize| u32::from_le_bytes(b[4 + 4 * i..8 + 4 * i].try_into().unwrap()) as usize;
        let (n, blob_len) = (f(0), f(2));
        let layers = (0..n).map(|l| core::array::from_fn(|k| u64_at(b, 40 + (l * 12 + k) * 8))).collect();
        let bo = 40 + n * 96;
        Chain { layers, blob: b[bo..bo + blob_len].to_vec(), src: f(3), dst: f(4), c_in: f(5), c_out: f(6), h_max: f(7), w: f(8) }
    }

    pub fn run(&self, h: usize, s: &mut Scratch) {
        for l in &self.layers {
            run_layer(&kpu::with_height(l, h), &self.blob, s);
        }
    }
}
