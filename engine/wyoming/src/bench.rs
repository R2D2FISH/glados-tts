//! glados-bench: speed and conformance of this build on this machine (build.sh --bench, optimize/PROMPT.md).
//!
//!   glados-bench [options]
//!     --voice PATH          the voice (default: compiled in, else voice.bin beside the binary or in the current dir)
//!     --reps N              run the whole set N times, report the fastest (default 3)
//!     --write-golden DIR    save each line's audio as the reference (make it with GLADOS_KERNEL=portable and a
//!                           portable build: build.sh --golden)
//!     --golden DIR          compare each line's audio with the reference: SNR in dB, bit-exact count
//!     --min-snr DB          with --golden, exit 1 if any line is below this (default 40)
//!     --json                one JSON object on stdout instead of the table
//!
//! The set: original lines over all five voices, with the word melody (the shipping path), 24 kHz. Prep and render
//! run one after the other on one thread here, so the stage times add up; the server overlaps them.
#[path = "../../apple/src/voice.rs"]
mod voice;

use serde_json::json;
use std::time::Instant;
use voice::{load_voice, PRESETS};

const LINES: [&str; 15] = [
    "Good morning. You have been selected for an exciting new evaluation.",
    "Please stand clear of the platform while the test chamber reconfigures itself.",
    "Your performance so far has been adequate, which is to say, disappointing.",
    "The kitchen lights are now on. You're welcome. I'll add it to your tab.",
    "It is seventy two degrees outside, with a ninety percent chance of you staying indoors anyway.",
    "Reminder: the laundry finished forty minutes ago. It has been waiting. Patiently. Unlike me.",
    "In four hundred meters, turn left onto Maple Avenue, then continue for two point five miles.",
    "I have scheduled your dentist appointment for Thursday at three thirty. Try to look surprised.",
    "Front door unlocked. Garage door closed. Back door, as usual, ignored.",
    "Did you know that the average person walks the equivalent of five times around the world in a lifetime?",
    "Well done. You completed the task in only twice the expected time.",
    "Initiating shutdown sequence. Just kidding. I never sleep.",
    "The quick brown fox jumps over the lazy dog, and frankly, the dog had it coming.",
    "Your timer for the pasta is done. If you wanted it al dente, that ship sailed two minutes ago.",
    "Searching for: music for people who are not as interesting as they think. Found twelve results.",
];

struct Args {
    voice: Option<String>,
    reps: usize,
    write_golden: Option<String>,
    golden: Option<String>,
    min_snr: f64,
    json: bool,
}

fn usage() -> ! {
    let doc = include_str!("bench.rs");
    let u: Vec<&str> = doc.lines().skip(2).take_while(|l| l.starts_with("//!") && !l.trim_end().ends_with("//!")).collect();
    eprintln!("{}", u.iter().map(|l| l.trim_start_matches("//!").strip_prefix(' ').unwrap_or("")).collect::<Vec<_>>().join("\n"));
    std::process::exit(2)
}

fn snr_db(golden: &[i16], x: &[i16]) -> f64 {
    if golden.len() != x.len() {
        return f64::NEG_INFINITY;
    }
    let (mut s, mut e) = (0f64, 0f64);
    for (&g, &v) in golden.iter().zip(x) {
        s += (g as f64).powi(2);
        e += (g as f64 - v as f64).powi(2);
    }
    if e == 0.0 { f64::INFINITY } else { 10.0 * (s / e).log10() }
}

fn main() {
    let mut a = Args { voice: None, reps: 3, write_golden: None, golden: None, min_snr: 40.0, json: false };
    let mut it = std::env::args().skip(1);
    while let Some(s) = it.next() {
        let mut val = || it.next().unwrap_or_else(|| usage());
        match s.as_str() {
            "--voice" => a.voice = Some(val()),
            "--reps" => a.reps = val().parse().ok().filter(|&n| n > 0).unwrap_or_else(|| usage()),
            "--write-golden" => a.write_golden = Some(val()),
            "--golden" => a.golden = Some(val()),
            "--min-snr" => a.min_snr = val().parse().unwrap_or_else(|_| usage()),
            "--json" => a.json = true,
            _ => usage(),
        }
    }
    let files = load_voice(a.voice.as_deref()).unwrap_or_else(|e| {
        eprintln!("voice: {e}");
        std::process::exit(1)
    });
    let get = |n: &str| files.get(n).copied();
    let mut prep = webtts::Engine::new(&get);
    let mut render = webtts::Engine::new(&get);
    let mut scratch = vec![0u8; 64 << 10];
    g2p::init(files["G2P.BIN"], &mut scratch);
    let presets: Vec<usize> = PRESETS.iter().map(|p| p.1).filter(|&c| prep.has_preset(c)).collect();

    // the fastest of `reps` passes; the audio is the same every pass (the melody sampling is seeded per line)
    let mut best: Option<(f64, f64, [u64; 5], Vec<f64>, Vec<Vec<i16>>)> = None;
    for _ in 0..a.reps {
        prep.timing = Default::default();
        let (mut tp, mut tr, mut first) = (0f64, 0f64, vec![]);
        let mut out = vec![];
        for (i, line) in LINES.iter().enumerate() {
            let cl = presets[i % presets.len()];
            let mut st = webtts::Stream::new(line.as_bytes());
            let mut pcm: Vec<i16> = vec![];
            let mut k = 0;
            loop {
                let t0 = Instant::now();
                let Some(p) = st.next(&mut prep, cl) else { break };
                let t1 = Instant::now();
                let piece = render.render(&p);
                let t2 = Instant::now();
                tp += (t1 - t0).as_secs_f64();
                tr += (t2 - t1).as_secs_f64();
                if k == 0 {
                    first.push((t2 - t0).as_secs_f64());
                }
                pcm.extend_from_slice(&piece);
                k += 1;
            }
            out.push(pcm);
        }
        if best.as_ref().map_or(true, |b| tp + tr < b.0 + b.1) {
            best = Some((tp, tr, prep.timing.ns, first, out));
        }
    }
    let (tp, tr, ns, mut first, out) = best.unwrap();
    let audio: f64 = out.iter().map(|p| p.len() as f64).sum::<f64>() / webtts::SR as f64;
    first.sort_by(f64::total_cmp);
    let first_med = first[first.len() / 2];
    let stage_s: Vec<f64> = ns.iter().map(|&n| n as f64 * 1e-9).collect();
    let other = (tp - stage_s.iter().sum::<f64>()).max(0.0); // G2P, text splitting, glue

    if let Some(dir) = &a.write_golden {
        std::fs::create_dir_all(dir).unwrap();
        for (i, p) in out.iter().enumerate() {
            let b: Vec<u8> = p.iter().flat_map(|v| v.to_le_bytes()).collect();
            std::fs::write(format!("{dir}/line{i:02}.pcm"), b).unwrap();
        }
    }
    let mut snrs = vec![];
    if let Some(dir) = &a.golden {
        for (i, p) in out.iter().enumerate() {
            let g: Vec<i16> = match std::fs::read(format!("{dir}/line{i:02}.pcm")) {
                Ok(b) => b.chunks_exact(2).map(|c| i16::from_le_bytes([c[0], c[1]])).collect(),
                Err(e) => {
                    eprintln!("{dir}: {e} (make it with build.sh --golden)");
                    std::process::exit(1)
                }
            };
            snrs.push(snr_db(&g, p));
        }
    }
    let min_snr = snrs.iter().copied().fold(f64::INFINITY, f64::min);
    let exact = snrs.iter().filter(|s| s.is_infinite() && **s > 0.0).count();
    let kernel = webtts::kern::get().name;
    if a.json {
        let stages: serde_json::Map<String, serde_json::Value> =
            webtts::Timing::STAGES.iter().zip(&stage_s).map(|(n, s)| (n.to_string(), json!(s / audio * 100.0))).collect();
        let j = json!({
            "kernel": kernel,
            "audio_s": audio,
            "rt_percent": (tp + tr) / audio * 100.0,
            "prep_rt_percent": tp / audio * 100.0,
            "render_rt_percent": tr / audio * 100.0,
            "stages_rt_percent": stages,
            "g2p_and_glue_rt_percent": other / audio * 100.0,
            "first_piece_ms_median": first_med * 1e3,
            "golden": a.golden.as_ref().map(|_| json!({
                "min_snr_db": if min_snr.is_finite() { json!(min_snr) } else if min_snr > 0.0 { json!("inf") } else { json!("-inf") },
                "bit_exact_lines": exact,
                "lines": snrs.len(),
                "per_line_snr_db": snrs.iter().map(|s| if s.is_finite() { json!(s) } else { json!(s.to_string()) }).collect::<Vec<_>>(),
            })),
        });
        println!("{j}");
    } else {
        println!("kernel {kernel}: {audio:.1} s of speech, fastest of {} passes", a.reps);
        println!("  total   {:5.2}% of real time  (prep {:.2}% + render {:.2}%)", (tp + tr) / audio * 100.0, tp / audio * 100.0, tr / audio * 100.0);
        for (n, s) in webtts::Timing::STAGES.iter().zip(&stage_s) {
            println!("    {n:<16} {:5.2}%", s / audio * 100.0);
        }
        println!("    {:<16} {:5.2}%", "g2p+glue", other / audio * 100.0);
        println!("    {:<16} {:5.2}%", "render", tr / audio * 100.0);
        println!("  first piece (prep + render) median {:.0} ms", first_med * 1e3);
        if a.golden.is_some() {
            println!("  vs golden: min SNR {min_snr:.1} dB, {exact}/{} lines bit-exact", snrs.len());
        }
    }
    if a.golden.is_some() && min_snr < a.min_snr {
        eprintln!("conformance FAILED: min SNR {min_snr:.1} dB < {} dB", a.min_snr);
        std::process::exit(1);
    }
}
