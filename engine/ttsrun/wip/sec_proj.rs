// ---- int8-weight matvec, hand-scheduled asm: shared by the head projection and TuneNet's convs ----
/// acc += W[2 rows] . x over n inputs, 8 frames at once. Per input: the 2 weight bytes and the 8 frame values load first
/// (r0 / r1 advance `ws` bytes, x `xs` bytes), then 2 int -> float converts and 16 fmadd.s, so nothing waits on its load
/// (the f32 dot2x8 this replaces: 1.9 cycles/MAC; the compiled loop stalled at 6.3). The caller applies the row scales.
#[inline(always)]
fn dot2x8_i8(px: *const f32, xs: usize, r0: *const i8, r1: *const i8, ws: usize, n: usize, a: &mut [f32; 8], b: &mut [f32; 8]) {
    let ([mut a0, mut a1, mut a2, mut a3, mut a4, mut a5, mut a6, mut a7], [mut b0, mut b1, mut b2, mut b3, mut b4, mut b5, mut b6, mut b7]) = (*a, *b);
    unsafe {
        core::arch::asm!(
            "2:",
            "lb {t0}, 0({p0})", "lb {t1}, 0({p1})",
            "flw {x0}, 0({px})", "flw {x1}, 4({px})", "flw {x2}, 8({px})", "flw {x3}, 12({px})",
            "flw {x4}, 16({px})", "flw {x5}, 20({px})", "flw {x6}, 24({px})", "flw {x7}, 28({px})",
            "add {p0}, {p0}, {ws}", "add {p1}, {p1}, {ws}", "add {px}, {px}, {xs}",
            "fcvt.s.w {w0}, {t0}", "fcvt.s.w {w1}, {t1}",
            "fmadd.s {a0}, {w0}, {x0}, {a0}", "fmadd.s {b0}, {w1}, {x0}, {b0}",
            "fmadd.s {a1}, {w0}, {x1}, {a1}", "fmadd.s {b1}, {w1}, {x1}, {b1}",
            "fmadd.s {a2}, {w0}, {x2}, {a2}", "fmadd.s {b2}, {w1}, {x2}, {b2}",
            "fmadd.s {a3}, {w0}, {x3}, {a3}", "fmadd.s {b3}, {w1}, {x3}, {b3}",
            "fmadd.s {a4}, {w0}, {x4}, {a4}", "fmadd.s {b4}, {w1}, {x4}, {b4}",
            "fmadd.s {a5}, {w0}, {x5}, {a5}", "fmadd.s {b5}, {w1}, {x5}, {b5}",
            "fmadd.s {a6}, {w0}, {x6}, {a6}", "fmadd.s {b6}, {w1}, {x6}, {b6}",
            "fmadd.s {a7}, {w0}, {x7}, {a7}", "fmadd.s {b7}, {w1}, {x7}, {b7}",
            "addi {n}, {n}, -1", "bnez {n}, 2b",
            a0 = inout(freg) a0, a1 = inout(freg) a1, a2 = inout(freg) a2, a3 = inout(freg) a3,
            a4 = inout(freg) a4, a5 = inout(freg) a5, a6 = inout(freg) a6, a7 = inout(freg) a7,
            b0 = inout(freg) b0, b1 = inout(freg) b1, b2 = inout(freg) b2, b3 = inout(freg) b3,
            b4 = inout(freg) b4, b5 = inout(freg) b5, b6 = inout(freg) b6, b7 = inout(freg) b7,
            w0 = out(freg) _, w1 = out(freg) _,
            x0 = out(freg) _, x1 = out(freg) _, x2 = out(freg) _, x3 = out(freg) _,
            x4 = out(freg) _, x5 = out(freg) _, x6 = out(freg) _, x7 = out(freg) _,
            t0 = out(reg) _, t1 = out(reg) _,
            p0 = inout(reg) r0 => _, p1 = inout(reg) r1 => _, px = inout(reg) px => _, n = inout(reg) n => _,
            xs = in(reg) xs, ws = in(reg) ws,
            options(nostack, readonly),
        );
    }
    *a = [a0, a1, a2, a3, a4, a5, a6, a7];
    *b = [b0, b1, b2, b3, b4, b5, b6, b7];
}

// ---- head projection, int8 weights (HEAD8.BIN: one scale per output row) ----
struct Weights {
    q: &'static [i8],  // [OUT][CH], 64-byte aligned rows
    s: &'static [f32], // [OUT] row scales
    b: &'static [f32], // [OUT]
}
static mut WEIGHTS: Option<Weights> = None;

#[inline(never)]
fn proj_rows(o0: usize, o1: usize) {
    let wt = unsafe { (*core::ptr::addr_of!(WEIGHTS)).as_ref().unwrap() };
    let xt = unsafe { &*core::ptr::addr_of!(XT) };
    let out = unsafe { &mut *core::ptr::addr_of_mut!(HD) };
    let mut o = o0;
    while o < o1 {
        let (mut a, mut b) = ([0.0f32; 8], [0.0f32; 8]);
        dot2x8_i8(xt.as_ptr() as *const f32, 32, wt.q[o * CH..].as_ptr(), wt.q[(o + 1) * CH..].as_ptr(), 1, CH, &mut a, &mut b);
        let (s0, s1, c0, c1) = (wt.s[o], wt.s[o + 1], wt.b[o], wt.b[o + 1]);
        out[o] = core::array::from_fn(|f| a[f] * s0 + c0);
        out[o + 1] = core::array::from_fn(|f| b[f] * s1 + c1);
        o += 2;
    }
}

