//! A Core ML model (.mlmodel: the Model protobuf, NeuralNetwork type) for a WNT2 conv chain, written directly: no
//! coremltools. The chain's f16 weights go in widened to f32 (exact; [co][ci/groups][k] is Core ML's conv layout with
//! kH = 1): Core ML rejects a conv whose weights and bias differ in precision, and the bias is f32.
//!
//! Time is the width: input "x" [c_in, 1, T], output "y" [c_out, 1, T], one model per T in BUCKETS, each with a fixed
//! shape (macOS 26 measured: enumerated shapes + `same` padding crash Core ML's compiler; a shape range compiles but
//! runs on the CPU only; fixed shapes put every layer on the Neural Engine). A line is zero-padded up to its bucket, and
//! "mask" [1, 1, T] (1 on the line's frames) zeroes the padding before every k > 1 conv, so the line's last frames see
//! the same zero border as on the CPU.

pub const BUCKETS: [usize; 12] = [128, 256, 384, 512, 640, 768, 896, 1024, 1280, 1536, 1792, 2112];

pub fn bucket(t: usize) -> Option<usize> {
    BUCKETS.iter().copied().find(|&b| b >= t)
}

fn f16_to_f32(h: u16) -> f32 {
    let (s, e, m) = ((h >> 15) as u32, ((h >> 10) & 0x1f) as u32, (h & 0x3ff) as u32);
    let mag = match e {
        0 => m as f32 * (1.0 / (1u32 << 24) as f32),
        31 => if m == 0 { f32::INFINITY } else { f32::NAN },
        _ => f32::from_bits(((e + 127 - 15) << 23) | (m << 13)),
    };
    if s == 1 { -mag } else { mag }
}

fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}

// ---- protobuf, the few wire types the spec needs ----
#[derive(Default)]
struct Pb(Vec<u8>);

impl Pb {
    fn varint(&mut self, mut v: u64) {
        while v >= 0x80 {
            self.0.push(v as u8 | 0x80);
            v >>= 7;
        }
        self.0.push(v as u8);
    }
    fn key(&mut self, field: u32, wire: u32) {
        self.varint(((field << 3) | wire) as u64);
    }
    fn uint(&mut self, field: u32, v: u64) -> &mut Self {
        self.key(field, 0);
        self.varint(v);
        self
    }
    fn bytes(&mut self, field: u32, b: &[u8]) -> &mut Self {
        self.key(field, 2);
        self.varint(b.len() as u64);
        self.0.extend_from_slice(b);
        self
    }
    fn msg(&mut self, field: u32, m: Pb) -> &mut Self {
        self.bytes(field, &m.0)
    }
    fn str(&mut self, field: u32, s: &str) -> &mut Self {
        self.bytes(field, s.as_bytes())
    }
    fn f32(&mut self, field: u32, v: f32) -> &mut Self {
        self.key(field, 5);
        self.0.extend_from_slice(&v.to_le_bytes());
        self
    }
    fn packed_u64(&mut self, field: u32, v: &[u64]) -> &mut Self {
        let mut p = Pb::default();
        for &x in v {
            p.varint(x);
        }
        self.bytes(field, &p.0)
    }
    fn packed_f32(&mut self, field: u32, v: &[f32]) -> &mut Self {
        let b: Vec<u8> = v.iter().flat_map(|x| x.to_le_bytes()).collect();
        self.bytes(field, &b)
    }
}

fn pb() -> Pb {
    Pb::default()
}

const FLOAT32: u64 = 65568; // ArrayFeatureType.ArrayDataType

/// FeatureDescription of a float32 [c, 1, t] array
fn feature(name: &str, c: usize, t: usize) -> Pb {
    let mut arr = pb();
    arr.packed_u64(1, &[c as u64, 1, t as u64]).uint(2, FLOAT32);
    let mut ty = pb();
    ty.msg(5, arr); // FeatureType.multiArrayType
    let mut f = pb();
    f.str(1, name).msg(3, ty);
    f
}

fn layer(name: &str, inputs: &[&str], output: &str, kind: u32, params: Pb) -> Pb {
    let mut l = pb();
    l.str(1, name);
    for i in inputs {
        l.str(2, i);
    }
    l.str(3, output).msg(kind, params);
    l
}

pub struct Spec {
    pub bytes: Vec<u8>,
    pub c_in: usize,
    pub c_out: usize,
}

/// The .mlmodel for a WNT2 file (tools/k210/web_export.py; native.rs reads the same) at T = t (a bucket). None for a
/// chain with fake-quant layers, which this builder does not map (no current voice has them).
pub fn build(b: &[u8], t: usize) -> Option<Spec> {
    if b.len() < 20 || &b[..4] != b"WNT2" {
        return None;
    }
    let (n, c_in, c_out, has_fq) = (u32_at(b, 4), u32_at(b, 8), u32_at(b, 12), u32_at(b, 16) != 0);
    if has_fq {
        return None;
    }
    let mut nn = pb();
    let mut o = 20;
    let mut cur = "x".to_string();
    let mut masks: Vec<usize> = vec![];
    for li in 0..n {
        let g = |i: usize| u32_at(b, o + 4 * i);
        let (dw, k, ci, co, act, q) = (g(0) != 0, g(1), g(2), g(3), g(4), g(5) != 0);
        if q || (dw && ci != co) || k % 2 == 0 {
            return None;
        }
        o += 32;
        let bias: Vec<f32> = (0..co).map(|i| f32::from_le_bytes(b[o + 4 * i..o + 4 * i + 4].try_into().unwrap())).collect();
        o += 4 * co;
        let nw = co * if dw { 1 } else { ci } * k;
        let w32: Vec<f32> = b[o..o + 2 * nw].chunks_exact(2).map(|h| f16_to_f32(u16::from_le_bytes([h[0], h[1]]))).collect();
        o = (o + 2 * nw).div_ceil(4) * 4;
        if k > 1 {
            // multiply can't broadcast [1,1,T] over channels (Core ML's compiler rejects it, then crashes): widen the
            // mask to ci channels once per channel count with a 1x1 conv of ones (exact), then multiply same shapes
            let mc = format!("mask{ci}");
            if !masks.contains(&ci) {
                masks.push(ci);
                let mut conv = pb();
                conv.uint(1, ci as u64).uint(2, 1).uint(10, 1).packed_u64(20, &[1, 1]).packed_u64(30, &[1, 1])
                    .packed_u64(40, &[1, 1]).msg(51, pb()).uint(70, 0).msg(90, std::mem::take(pb().packed_f32(1, &vec![1.0; ci])));
                nn.msg(1, layer(&mc, &["mask"], &mc, 100, conv));
            }
            let m = format!("m{li}");
            nn.msg(1, layer(&m, &[&cur, &mc], &m, 231, pb())); // multiply
            cur = m;
        }
        // ConvolutionLayerParams: outputChannels, kernelChannels, nGroups, kernelSize, stride, dilation, same, hasBias,
        // weights, bias (both floatValue)
        let mut conv = pb();
        conv.uint(1, co as u64).uint(2, if dw { 1 } else { ci } as u64).uint(10, if dw { co } else { 1 } as u64)
            .packed_u64(20, &[1, k as u64]).packed_u64(30, &[1, 1]).packed_u64(40, &[1, 1]).msg(51, pb())
            .uint(70, 1).msg(90, std::mem::take(pb().packed_f32(1, &w32))).msg(91, std::mem::take(pb().packed_f32(1, &bias)));
        let c = format!("c{li}");
        let out = if li + 1 == n && act != 1 { "y".to_string() } else { c.clone() };
        nn.msg(1, layer(&c, &[&cur], &out, 100, conv));
        cur = out;
        if act == 1 {
            let a = if li + 1 == n { "y".to_string() } else { format!("a{li}") };
            let mut leaky = pb();
            leaky.f32(1, 0.1);
            let mut ap = pb();
            ap.msg(15, leaky); // ActivationParams.leakyReLU
            nn.msg(1, layer(&a, &[&cur], &a, 130, ap));
            cur = a;
        }
    }
    let mut desc = pb();
    desc.msg(1, feature("x", c_in, t)).msg(1, feature("mask", 1, t)).msg(10, feature("y", c_out, t));
    let mut model = pb();
    model.uint(1, 4).msg(2, desc).msg(500, nn); // specificationVersion 4 (iOS 13 / macOS 10.15)
    Some(Spec { bytes: model.0, c_in, c_out })
}
