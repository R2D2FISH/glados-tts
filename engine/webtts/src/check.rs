//! Native check of webtts against tts_export's references: the test lines' tokens (LINEn.BIN) through the pipeline,
//! the audio vs ref/REFn.RAW (SNR, dB), and the speed.
//!   cargo run --release --target x86_64-unknown-linux-gnu --no-default-features --bin webcheck -- EXPORT_DIR
use std::time::Instant;

fn main() {
    let dir = std::path::PathBuf::from(std::env::args().nth(1).expect("EXPORT_DIR (sd/ and ref/)"));
    let sd = dir.join("sd");
    let file = |n: &str| std::fs::read(sd.join(n)).ok().map(|b| webtts::leak(&b));
    let t0 = Instant::now();
    let mut eng = webtts::Engine::new(&file);
    println!("loaded in {:.2} s", t0.elapsed().as_secs_f64());
    // the melody model vs PyTorch on MELT.BIN (web_export --lm)
    if let (Some(m), Ok(b)) = (eng.melody.as_ref(), std::fs::read(sd.join("MELT.BIN"))) {
        let g = |k: usize| u32::from_le_bytes(b[4 * k..4 * k + 4].try_into().unwrap()) as usize;
        let (ns, ind, nc) = (g(0), g(1), g(2));
        let f = |o: usize, n: usize| -> Vec<f32> { (0..n).map(|i| f32::from_le_bytes(b[o + 4 * i..o + 4 * i + 4].try_into().unwrap())).collect() };
        let rows = f(12, ns * ind);
        let want = f(12 + 4 * ns * ind, ns * nc);
        let got = m.logits(&rows);
        let err = got.iter().zip(&want).map(|(a, b)| (a - b).abs()).fold(0.0f32, f32::max);
        let am = |v: &[f32]| v.chunks(nc).map(|r| r.iter().enumerate().fold((0, f32::MIN), |b, (i, &x)| if x > b.1 { (i, x) } else { b }).0).collect::<Vec<_>>();
        println!("melody vs PyTorch: {ns} segments, max |logit diff| {err:.2e}, codes {}", if am(&got) == am(&want) { "identical" } else { "DIFFER" });
    }
    eng.use_melody = std::env::var("NO_MELODY").is_err();
    if let Ok(t) = std::env::var("MELODY_TEMP") {
        eng.melody_temp = t.parse().expect("MELODY_TEMP: a number (0 = greedy, as refs before 2026-11-11)");
    }
    for i in 0.. {
        let Ok(b) = std::fs::read(sd.join(format!("LINE{i}.BIN"))) else { break };
        let g = |k: usize| u32::from_le_bytes(b[4 * k..4 * k + 4].try_into().unwrap()) as usize;
        assert_eq!(g(0), 0x344E494C, "LIN4");
        let (t_host, cl, nt) = (g(1), g(4), g(9));
        let tok: Vec<u16> = (0..nt).map(|k| u16::from_le_bytes([b[40 + 2 * k], b[41 + 2 * k]])).collect();
        let (f0b, hb) = (g(7), 40 + (2 * nt + 3) / 4 * 4);
        if std::env::var("HOST_F0MAP").is_ok() && f0b > 0 {
            eng.f0_map_override = Some(b[hb..hb + f0b].to_vec());
        }
        let t1 = Instant::now();
        let p = eng.prep(&tok, cl).expect("line too long");
        let tp = t1.elapsed().as_secs_f64();
        if f0b > 0 {
            let host = &b[hb..hb + f0b];
            let d: Vec<usize> = (0..f0b.min(eng.f0_map.len())).filter(|&k| host[k] != eng.f0_map[k]).collect();
            println!("  F0Net input map: {} / {f0b} bytes differ (built {}), first at {:?}", d.len(), eng.f0_map.len(), d.first());
        }
        std::fs::write(format!("/dev/shm/webcheck_codes{i}.u8"), &eng.codes).unwrap();
        std::fs::write(format!("/dev/shm/webcheck_raw{i}.f32"), eng.raw.iter().flat_map(|v| v.to_le_bytes()).collect::<Vec<u8>>()).unwrap();
        std::fs::write(format!("/dev/shm/webcheck_f0e{i}.f32"), p.f0e.iter().flat_map(|v| v.to_le_bytes()).collect::<Vec<u8>>()).unwrap();
        let y = eng.render(&p);
        let tr = t1.elapsed().as_secs_f64() - tp;
        let r = std::fs::read(dir.join(format!("ref/REF{i}.RAW"))).unwrap();
        let r: Vec<i16> = r.chunks(2).map(|c| i16::from_le_bytes([c[0], c[1]])).collect();
        let n = y.len().min(r.len());
        let (mut se, mut sn) = (0f64, 0f64);
        for k in 0..n {
            let (a, b) = (y[k] as f64, r[k] as f64);
            se += b * b;
            sn += (a - b) * (a - b);
        }
        let secs = y.len() as f64 / webtts::SR as f64;
        println!("LINE{i}: preset {cl}, {nt} tokens, frames {} (host {t_host}), {} vs {} samples, SNR {:.1} dB | prep {:.0} ms, render {:.0} ms = {:.0}% of real time",
                 p.t, y.len(), r.len(), 10.0 * (se / sn.max(1e-9)).log10(), tp * 1e3, tr * 1e3, (tp + tr) / secs * 100.0);
        std::fs::write(format!("/dev/shm/webcheck{i}.raw"), y.iter().flat_map(|v| v.to_le_bytes()).collect::<Vec<u8>>()).unwrap();
    }
}
