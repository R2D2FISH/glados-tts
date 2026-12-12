//! glados: the student TTS on Apple silicon (preliminary). webtts's pipeline with its native backend (f16 weights, f32
//! compute: WF0Pc/WF0Lc/WDEC.BIN + MELO.BIN, web_export.py), the G2P compiled in, CoreAudio playback.
//!
//!   glados [options] "text to say"        (or the text on stdin, or -f FILE: one paragraph per line, '#' lines skipped)
//!     -p, --preset NAME|N   sarcasm (default), deadpan, announcer, taunt, rant, or a cluster number
//!     --no-melody           F0Net alone, without the word melody model
//!     -o FILE.wav           write the speech instead of playing it
//!     --gain DB             playback level (default -30: new audio paths start quiet)
//!     --voice PATH          a WTB1 voice bundle or a directory of card files (default: compiled in, else voice.bin
//!                           beside the binary or in the current directory)
//!     --compute UNITS       where F0Net and the decoder run: ane (default: Neural Engine), all, gpu, cpu (Core ML's), or
//!                           rust (no Core ML: native.rs on the CPU)
//!     --dump-mlmodel DIR    write the voice's Core ML models (.mlmodel) to DIR and exit
//!     -v                    per-piece timings
//!
//! The conv chains run on Core ML: their .mlmodel is built here from the voice's own weights (mlspec.rs, no
//! coremltools) and compiled by Core ML on first use, then cached. Everything else is Rust on the CPU.
//!
//! Like the board, one thread prepares the next piece (G2P, PhonemeNet, F0Net, TuneGRU, decoder) while another
//! renders the current one (head + iSTFT) and the audio queue plays the one before.
mod audio;

#[cfg(target_os = "macos")]
use glados_apple::coreml;
use glados_apple::mlspec;
use glados_apple::voice::{load_voice, PRESETS};

use std::io::Read;
use std::sync::mpsc::{sync_channel, RecvTimeoutError};
use std::time::{Duration, Instant};

fn write_wav(path: &str, pcm: &[i16], sr: u32) -> std::io::Result<()> {
    let n = (pcm.len() * 2) as u32;
    let mut b = Vec::with_capacity(44 + n as usize);
    b.extend_from_slice(b"RIFF");
    b.extend_from_slice(&(36 + n).to_le_bytes());
    b.extend_from_slice(b"WAVEfmt ");
    for v in [16u32, 1 | (1 << 16), sr, sr * 2, 2 | (16 << 16)] {
        b.extend_from_slice(&v.to_le_bytes());
    }
    b.extend_from_slice(b"data");
    b.extend_from_slice(&n.to_le_bytes());
    b.extend(pcm.iter().flat_map(|v| v.to_le_bytes()));
    std::fs::write(path, b)
}

struct Args {
    text: Vec<String>, // paragraphs
    preset: usize,
    melody: bool,
    out: Option<String>,
    gain: f32,
    voice: Option<String>,
    compute: String,
    dump: Option<String>,
    verbose: bool,
}

fn usage() -> ! {
    let doc = include_str!("main.rs");
    let u: Vec<&str> = doc.lines().skip(3).take_while(|l| l.starts_with("//!") && !l.trim_end().ends_with("//!")).collect();
    eprintln!("{}", u.iter().map(|l| l.trim_start_matches("//!").strip_prefix(' ').unwrap_or("")).collect::<Vec<_>>().join("\n"));
    std::process::exit(2)
}

fn parse_args() -> Args {
    let mut a = Args { text: vec![], preset: 0, melody: true, out: None, gain: -30.0, voice: None, compute: "ane".into(), dump: None, verbose: false };
    let mut it = std::env::args().skip(1);
    let mut words = vec![];
    let mut file = None;
    while let Some(s) = it.next() {
        let mut val = || it.next().unwrap_or_else(|| usage());
        match s.as_str() {
            "-p" | "--preset" => {
                let v = val();
                a.preset = PRESETS.iter().find(|p| p.0 == v).map(|p| p.1).or_else(|| v.parse().ok()).unwrap_or_else(|| usage());
            }
            "--no-melody" => a.melody = false,
            "-o" => a.out = Some(val()),
            "--gain" => a.gain = val().parse().unwrap_or_else(|_| usage()),
            "--voice" => a.voice = Some(val()),
            "-f" => file = Some(val()),
            "--compute" => a.compute = val(),
            "--dump-mlmodel" => a.dump = Some(val()),
            "-v" => a.verbose = true,
            "-h" | "--help" => usage(),
            _ if s.starts_with('-') && s.len() > 1 => usage(),
            _ => words.push(s),
        }
    }
    let raw = match file {
        Some(f) => std::fs::read_to_string(&f).unwrap_or_else(|e| {
            eprintln!("{f}: {e}");
            std::process::exit(1)
        }),
        None if !words.is_empty() => words.join(" "),
        None if a.dump.is_some() => String::new(),
        None => {
            let mut s = String::new();
            std::io::stdin().read_to_string(&mut s).ok();
            s
        }
    };
    a.text = raw.lines().map(str::trim).filter(|l| !l.is_empty() && !l.starts_with('#')).map(String::from).collect();
    if a.text.is_empty() && a.dump.is_none() {
        usage();
    }
    a
}

struct Piece {
    pcm: Vec<i16>,
    text: String,
}

fn main() {
    let a = parse_args();
    let files = load_voice(a.voice.as_deref()).unwrap_or_else(|e| {
        eprintln!("voice: {e}");
        std::process::exit(1)
    });
    if let Some(dir) = &a.dump {
        std::fs::create_dir_all(dir).ok();
        let mut names: Vec<&String> = files.keys().filter(|n| n.starts_with("WF0") || *n == "WDEC.BIN").collect();
        names.sort();
        for n in names {
            match mlspec::build(files[n], mlspec::BUCKETS[0]) { // one bucket (T=128); the runtime builds each bucket it uses
                Some(s) => {
                    let p = std::path::Path::new(dir).join(n.replace(".BIN", ".mlmodel"));
                    std::fs::write(&p, &s.bytes).unwrap();
                    println!("{}: {} -> {} channels, {} bytes", p.display(), s.c_in, s.c_out, s.bytes.len());
                }
                None => println!("{n}: not mappable"),
            }
        }
        return;
    }
    let t0 = Instant::now();
    // two engines over the same file bytes: prep's and render's (each parses the weights it runs; ~a few MB each)
    let get = |n: &str| files.get(n).copied();
    let mut prep_eng = webtts::Engine::new(&get);
    let mut render_eng = webtts::Engine::new(&get);
    if !prep_eng.native() {
        eprintln!("voice: no native decoder (WDEC.BIN); this build does not run the KPU emulation path");
        std::process::exit(1);
    }
    if !prep_eng.has_preset(a.preset) {
        eprintln!("voice: no preset {} in this voice", a.preset);
        std::process::exit(1);
    }
    prep_eng.use_melody = a.melody;
    let units = match a.compute.as_str() {
        "rust" => None,
        #[cfg(target_os = "macos")]
        "ane" => Some(coreml::Units::Ane),
        #[cfg(target_os = "macos")]
        "all" => Some(coreml::Units::All),
        #[cfg(target_os = "macos")]
        "gpu" => Some(coreml::Units::Gpu),
        #[cfg(target_os = "macos")]
        "cpu" => Some(coreml::Units::Cpu),
        #[cfg(not(target_os = "macos"))]
        "ane" => None::<()>, // the default: no Core ML off the Mac
        _ => usage(),
    };
    #[cfg(target_os = "macos")]
    if let Some(u) = units {
        // the chains this preset uses
        let names: Vec<String> = ["WDEC.BIN".to_string(), format!("WF0P{}.BIN", a.preset), format!("WF0L{}.BIN", a.preset)].into();
        let ane = coreml::Ane::load(&files, &names, u, a.verbose, false);
        if ane.len() > 0 {
            prep_eng.accel = Some(Box::new(ane));
        }
    }
    #[cfg(not(target_os = "macos"))]
    let _ = units;
    if a.melody && prep_eng.melody.is_none() {
        eprintln!("note: this voice has no melody model (MELO.BIN); F0Net alone");
    }
    let g2p_blob = files["G2P.BIN"];
    if a.verbose {
        eprintln!("loaded in {:.2} s", t0.elapsed().as_secs_f64());
    }

    let (tx_prep, rx_prep) = sync_channel::<(webtts::Prepped, String, f64)>(1);
    let (tx_pcm, rx_pcm) = sync_channel::<Piece>(1);
    let (preset, verbose, text) = (a.preset, a.verbose, a.text.clone());
    let prep = std::thread::spawn(move || {
        let mut scratch = vec![0u8; 64 << 10];
        g2p::init(g2p_blob, &mut scratch);
        for para in &text {
            let mut st = webtts::Stream::new(para.as_bytes());
            loop {
                let t = Instant::now();
                let Some(p) = st.next(&mut prep_eng, preset) else { break };
                let shown = String::from_utf8_lossy(st.last_text()).into_owned();
                if tx_prep.send((p, shown, t.elapsed().as_secs_f64())).is_err() {
                    return;
                }
            }
        }
    });
    let render = std::thread::spawn(move || {
        for (p, text, tp) in rx_prep {
            let t = Instant::now();
            let pcm = render_eng.render(&p);
            if verbose {
                let secs = pcm.len() as f64 / webtts::SR as f64;
                let tr = t.elapsed().as_secs_f64();
                eprintln!("  [{secs:5.2} s audio: prep {:4.0} ms, render {:4.0} ms = {:3.0}% + {:3.0}% of real time]",
                          tp * 1e3, tr * 1e3, tp / secs * 100.0, tr / secs * 100.0);
            }
            if tx_pcm.send(Piece { pcm, text }).is_err() {
                return;
            }
        }
    });

    if let Some(out) = &a.out {
        let mut all = vec![];
        for p in rx_pcm {
            println!("{}", p.text);
            all.extend_from_slice(&p.pcm);
            all.extend(std::iter::repeat_n(0i16, webtts::SR / 4)); // the board's pause between pieces
        }
        write_wav(out, &all, webtts::SR as u32).unwrap_or_else(|e| {
            eprintln!("{out}: {e}");
            std::process::exit(1)
        });
        if verbose {
            eprintln!("{:.1} s of speech in {:.2} s", all.len() as f64 / webtts::SR as f64, t0.elapsed().as_secs_f64());
        }
    } else {
        let player = audio::Player::new(webtts::SR as u32, a.gain).unwrap_or_else(|e| {
            eprintln!("audio: {e}");
            std::process::exit(1)
        });
        // each piece's text is printed as it starts playing
        let (mut queued, mut lines): (u64, Vec<(u64, String)>) = (0, vec![]);
        let mut open = true;
        while open || !lines.is_empty() {
            if open {
                match rx_pcm.recv_timeout(Duration::from_millis(15)) {
                    Ok(p) => {
                        // a piece that arrives late starts now, not in the past
                        queued = queued.max(player.played() + player.pending() as u64);
                        lines.push((queued, p.text));
                        player.push(&p.pcm);
                        player.push(&vec![0; webtts::SR / 4]);
                        queued += (p.pcm.len() + webtts::SR / 4) as u64;
                    }
                    Err(RecvTimeoutError::Timeout) => {}
                    Err(RecvTimeoutError::Disconnected) => open = false,
                }
            } else {
                std::thread::sleep(Duration::from_millis(15));
            }
            let now = player.played();
            while lines.first().is_some_and(|l| l.0 <= now) {
                println!("{}", lines.remove(0).1);
            }
        }
        player.finish();
    }
    prep.join().ok();
    render.join().ok();
}
