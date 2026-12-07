//! glados-wyoming: the student GLaDOS TTS as a Wyoming protocol server (Home Assistant, Rhasspy, satellites).
//!
//!   glados-wyoming [options]
//!     --uri URI             tcp://HOST:PORT or unix://PATH (default tcp://0.0.0.0:10200)
//!     --voice PATH          a WTB1 voice bundle or a directory of card files (default: compiled in, else voice.bin
//!                           beside the binary or in the current directory)
//!     -p, --preset NAME|N   the voice used when a request names none: sarcasm (default), deadpan, announcer, taunt,
//!                           rant, or a cluster number
//!     --no-melody           F0Net alone, without the word melody model
//!     --chunk N             samples per audio-chunk event (default 2048, 85 ms)
//!     --pause MS            silence between pieces and sentences (default 250, the board's)
//!     -v                    log each request and per-piece timings
//!
//! Audio is 24 kHz, 16-bit, mono. One pipeline serves every connection in request order, like the board and the
//! Mac CLI: a prep thread (G2P, PhonemeNet, F0Net, melody, TuneGRU, decoder) runs one piece ahead of a render thread
//! (head + iSTFT), and each piece's audio is sent as soon as it is rendered. Streaming text (synthesize-start/-chunk/
//! -stop) is cut at sentence ends and spoken while the rest arrives.
#[path = "../../apple/src/voice.rs"]
mod voice;
mod wire;

use serde_json::{json, Value};
use std::io::{BufReader, BufWriter, Read, Write};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{channel, sync_channel, Receiver, Sender, SyncSender};
use std::sync::Arc;
use std::time::Instant;
use voice::{load_voice, PRESETS};

const ATTRIBUTION: (&str, &str) = ("R2D2FISH", "https://github.com/R2D2FISH/glados-tts");

struct Args {
    uri: String,
    voice: Option<String>,
    preset: usize,
    melody: bool,
    chunk: usize,
    pause: usize, // samples
    verbose: bool,
}

fn usage() -> ! {
    let doc = include_str!("main.rs");
    let u: Vec<&str> = doc.lines().skip(2).take_while(|l| l.starts_with("//!") && !l.trim_end().ends_with("//!")).collect();
    eprintln!("{}", u.iter().map(|l| l.trim_start_matches("//!").strip_prefix(' ').unwrap_or("")).collect::<Vec<_>>().join("\n"));
    std::process::exit(2)
}

fn preset_by_name(v: &str) -> Option<usize> {
    PRESETS.iter().find(|p| p.0.eq_ignore_ascii_case(v)).map(|p| p.1).or_else(|| v.parse().ok())
}

fn parse_args() -> Args {
    let mut a = Args { uri: "tcp://0.0.0.0:10200".into(), voice: None, preset: 0, melody: true, chunk: 2048, pause: webtts::SR / 4, verbose: false };
    let mut it = std::env::args().skip(1);
    while let Some(s) = it.next() {
        let mut val = || it.next().unwrap_or_else(|| usage());
        match s.as_str() {
            "--uri" => a.uri = val(),
            "--voice" => a.voice = Some(val()),
            "-p" | "--preset" => a.preset = preset_by_name(&val()).unwrap_or_else(|| usage()),
            "--no-melody" => a.melody = false,
            "--chunk" => a.chunk = val().parse().ok().filter(|&n| n > 0).unwrap_or_else(|| usage()),
            "--pause" => a.pause = val().parse::<usize>().unwrap_or_else(|_| usage()) * webtts::SR / 1000,
            "-v" => a.verbose = true,
            _ => usage(),
        }
    }
    a
}

// ---- the pipeline: one prep thread, one render thread, shared by every connection ----

/// What a connection's writer sends, in order.
enum Out {
    Start,
    Pcm(Vec<i16>),
    Stop,
    Event(&'static str, Value),
    Error(String),
}

struct Speak {
    text: String,
    preset: usize,
    start: bool,      // send audio-start before it
    stop: bool,       // send audio-stop after it
    lead_pause: bool, // silence before its first piece (a later sentence of the same reply)
}

enum Work {
    Speak(Speak),
    Pass(Out), // an event that must follow the audio queued before it (synthesize-stopped)
}

struct Job {
    work: Work,
    out: Sender<Out>,
    cancel: Arc<AtomicBool>, // the connection is gone: skip the rest
}

enum Item {
    Piece(webtts::Prepped, bool, f64, String), // prepared piece, pause before it, prep seconds, its text
    Out(Out),
}

fn panic_text(e: &(dyn std::any::Any + Send)) -> String {
    e.downcast_ref::<&str>().map(|s| s.to_string()).or_else(|| e.downcast_ref::<String>().cloned()).unwrap_or_else(|| "internal error".into())
}

fn start_pipeline(files: &voice::Files, a: &Args) -> SyncSender<Job> {
    let get = |n: &str| files.get(n).copied();
    let mut prep_eng = webtts::Engine::new(&get);
    let mut render_eng = webtts::Engine::new(&get);
    prep_eng.use_melody = a.melody;
    let g2p_blob = files["G2P.BIN"];
    let (tx_job, rx_job) = sync_channel::<Job>(64);
    let (tx_item, rx_item) = sync_channel::<(Item, Sender<Out>, Arc<AtomicBool>)>(1);
    let verbose = a.verbose;
    std::thread::Builder::new().name("prep".into()).spawn(move || {
        let mut scratch = vec![0u8; 64 << 10];
        g2p::init(g2p_blob, &mut scratch);
        for job in rx_job {
            let send = |it: Item| tx_item.send((it, job.out.clone(), job.cancel.clone())).is_ok();
            let s = match job.work {
                Work::Pass(o) => {
                    send(Item::Out(o));
                    continue;
                }
                Work::Speak(s) => s,
            };
            if job.cancel.load(Ordering::Relaxed) {
                continue;
            }
            if s.start {
                send(Item::Out(Out::Start));
            }
            let mut st = webtts::Stream::new(s.text.as_bytes());
            let mut pause = s.lead_pause;
            while !job.cancel.load(Ordering::Relaxed) {
                let t = Instant::now();
                match catch_unwind(AssertUnwindSafe(|| st.next(&mut prep_eng, s.preset))) {
                    Ok(Some(p)) => {
                        let shown = if verbose { String::from_utf8_lossy(st.last_text()).into_owned() } else { String::new() };
                        send(Item::Piece(p, pause, t.elapsed().as_secs_f64(), shown));
                        pause = true;
                    }
                    Ok(None) => break,
                    Err(e) => {
                        let m = panic_text(&*e);
                        eprintln!("prep failed: {m}");
                        send(Item::Out(Out::Error(format!("speech preparation failed: {m}"))));
                        break;
                    }
                }
            }
            if s.stop {
                send(Item::Out(Out::Stop));
            }
        }
    }).unwrap();
    let pause_len = a.pause;
    std::thread::Builder::new().name("render".into()).spawn(move || {
        for (it, out, cancel) in rx_item {
            match it {
                Item::Out(o) => {
                    let _ = out.send(o);
                }
                Item::Piece(p, pause, tp, text) => {
                    if cancel.load(Ordering::Relaxed) {
                        continue;
                    }
                    let t = Instant::now();
                    match catch_unwind(AssertUnwindSafe(|| render_eng.render(&p))) {
                        Ok(pcm) => {
                            if verbose {
                                let secs = pcm.len() as f64 / webtts::SR as f64;
                                let tr = t.elapsed().as_secs_f64();
                                eprintln!("  [{secs:5.2} s: prep {:4.0} ms, render {:4.0} ms = {:3.0}% + {:3.0}% RT] {text}",
                                          tp * 1e3, tr * 1e3, tp / secs * 100.0, tr / secs * 100.0);
                            }
                            if pause && pause_len > 0 {
                                let _ = out.send(Out::Pcm(vec![0; pause_len]));
                            }
                            let _ = out.send(Out::Pcm(pcm));
                        }
                        Err(e) => {
                            let m = panic_text(&*e);
                            eprintln!("render failed: {m}");
                            let _ = out.send(Out::Error(format!("rendering failed: {m}")));
                        }
                    }
                }
            }
        }
    }).unwrap();
    tx_job
}

// ---- streaming text: where a sentence ends ----

const ABBREV: [&str; 16] = ["mr", "mrs", "ms", "dr", "st", "jr", "sr", "vs", "prof", "mt", "no", "e.g", "i.e", "approx", "fig", "cf"];

/// The end (byte offset) of the last complete sentence in `s`, if text has started after it: a run of . ! ? … (and
/// closing quotes or brackets) followed by whitespace and more text, or a line break. Not after a known abbreviation
/// or a single letter (an initial).
fn sentence_cut(s: &str) -> Option<usize> {
    let ch: Vec<(usize, char)> = s.char_indices().collect();
    let end_of = |k: usize| ch.get(k).map_or(s.len(), |c| c.0);
    let mut cut = None;
    let mut k = 0;
    while k < ch.len() {
        let c = ch[k].1;
        if !matches!(c, '.' | '!' | '?' | '…' | '\n') {
            k += 1;
            continue;
        }
        let mut j = k + 1;
        if c != '\n' {
            while j < ch.len() && matches!(ch[j].1, '.' | '!' | '?' | '…' | '"' | '\'' | ')' | ']' | '”' | '’' | '»') {
                j += 1;
            }
        }
        let mut w = j;
        while w < ch.len() && ch[w].1.is_whitespace() {
            w += 1;
        }
        let spaced = w > j || c == '\n';
        let more = w < ch.len();
        let abbrev = c == '.' && {
            let word = s[..ch[k].0].rsplit(|x: char| x.is_whitespace() || x == '(' || x == '"').next().unwrap_or("").to_ascii_lowercase();
            word.chars().count() == 1 || ABBREV.contains(&word.as_str())
        };
        if spaced && more && !abbrev {
            cut = Some(end_of(j));
        }
        k = j.max(k + 1);
    }
    cut
}

// ---- a connection ----

fn info(files_presets: &[(String, usize)]) -> Value {
    let attr = json!({ "name": ATTRIBUTION.0, "url": ATTRIBUTION.1 });
    let voices: Vec<Value> = files_presets.iter().map(|(name, cl)| json!({
        "name": name,
        "description": format!("GLaDOS ({name}, cluster {cl})"),
        "attribution": attr,
        "installed": true,
        "version": env!("CARGO_PKG_VERSION"),
        "languages": ["en_US"],
        "speakers": null,
    })).collect();
    json!({
        "tts": [{
            "name": "glados",
            "description": "GLaDOS (student TTS, CPU)",
            "attribution": attr,
            "installed": true,
            "version": env!("CARGO_PKG_VERSION"),
            "voices": voices,
            "supports_synthesize_streaming": true,
        }],
        "asr": [], "handle": [], "intent": [], "wake": [], "mic": [], "snd": [],
    })
}

struct Shared {
    jobs: SyncSender<Job>,
    info: Value,
    presets: Vec<(String, usize)>,
    default_preset: usize,
    chunk: usize,
    verbose: bool,
}

fn writer(mut w: BufWriter<Box<dyn Write + Send>>, rx: Receiver<Out>, cancel: Arc<AtomicBool>, chunk: usize) {
    let fmt = json!({ "rate": webtts::SR, "width": 2, "channels": 1 });
    let empty = json!({});
    let mut bytes = Vec::with_capacity(chunk * 2);
    for o in rx {
        let r = match o {
            Out::Start => wire::write_event(&mut w, "audio-start", &fmt, &[]),
            Out::Stop => wire::write_event(&mut w, "audio-stop", &empty, &[]),
            Out::Event(ty, d) => wire::write_event(&mut w, ty, &d, &[]),
            Out::Error(text) => wire::write_event(&mut w, "error", &json!({ "text": text, "code": "glados-tts" }), &[]),
            Out::Pcm(pcm) => pcm.chunks(chunk).try_for_each(|c| {
                bytes.clear();
                bytes.extend(c.iter().flat_map(|v| v.to_le_bytes()));
                wire::write_event(&mut w, "audio-chunk", &fmt, &bytes)
            }),
        }
        .and_then(|_| w.flush());
        if r.is_err() {
            cancel.store(true, Ordering::Relaxed);
            return;
        }
    }
}

fn handle(rd: Box<dyn Read + Send>, wr: Box<dyn Write + Send>, peer: String, sh: Arc<Shared>) {
    let (tx, rx) = channel::<Out>();
    let cancel = Arc::new(AtomicBool::new(false));
    let (c2, chunk) = (cancel.clone(), sh.chunk);
    let wt = std::thread::spawn(move || writer(BufWriter::with_capacity(64 << 10, wr), rx, c2, chunk));
    let mut rd = BufReader::new(rd);
    let voice_of = |d: &serde_json::Map<String, Value>| -> usize {
        let name = d.get("voice").and_then(|v| v.get("name")).and_then(Value::as_str);
        match name {
            Some(n) => sh.presets.iter().find(|p| p.0.eq_ignore_ascii_case(n)).map(|p| p.1)
                .or_else(|| preset_by_name(n).filter(|c| sh.presets.iter().any(|p| p.1 == *c)))
                .unwrap_or(sh.default_preset),
            None => sh.default_preset,
        }
    };
    let submit = |work: Work| sh.jobs.send(Job { work, out: tx.clone(), cancel: cancel.clone() }).is_ok();
    // a streamed request: its voice, the text not yet spoken, whether a sentence was sent already
    let mut streaming: Option<(usize, String, bool)> = None;
    loop {
        let ev = match wire::read_event(&mut rd) {
            Ok(Some(ev)) => ev,
            Ok(None) => break,
            Err(e) => {
                if sh.verbose {
                    eprintln!("{peer}: {e}");
                }
                break;
            }
        };
        let text = ev.data.get("text").and_then(Value::as_str).unwrap_or("");
        match ev.ty.as_str() {
            "describe" => {
                let _ = tx.send(Out::Event("info", sh.info.clone()));
            }
            "ping" => {
                let _ = tx.send(Out::Event("pong", json!({ "text": text })));
            }
            "synthesize" => {
                // during a stream this is the client's copy of the whole text, sent for older servers: ignored
                if streaming.is_some() {
                    continue;
                }
                let preset = voice_of(&ev.data);
                if sh.verbose {
                    eprintln!("{peer}: synthesize [{}] {text:?}", PRESETS.iter().find(|p| p.1 == preset).map_or("?", |p| p.0));
                }
                // each non-empty line is spoken on its own (a line break ends a sentence)
                let lines: Vec<&str> = text.lines().map(str::trim).filter(|l| !l.is_empty()).collect();
                if lines.is_empty() {
                    let _ = tx.send(Out::Start);
                    let _ = tx.send(Out::Stop);
                }
                for (i, l) in lines.iter().enumerate() {
                    submit(Work::Speak(Speak { text: l.to_string(), preset, start: i == 0, stop: i + 1 == lines.len(), lead_pause: i > 0 }));
                }
            }
            "synthesize-start" => {
                if sh.verbose {
                    eprintln!("{peer}: synthesize-start");
                }
                streaming = Some((voice_of(&ev.data), String::new(), false));
            }
            "synthesize-chunk" => {
                let Some((preset, buf, sent)) = streaming.as_mut() else { continue };
                buf.push_str(text);
                // no sentence end for a long while (a list, a run-on): speak up to the last space anyway
                let cut = sentence_cut(buf).or_else(|| (buf.len() > 2000).then(|| buf.rfind(char::is_whitespace)).flatten());
                if let Some(cut) = cut {
                    let said: String = buf.drain(..cut).collect();
                    let said = said.trim();
                    if !said.is_empty() {
                        if sh.verbose {
                            eprintln!("{peer}:   sentence {said:?}");
                        }
                        submit(Work::Speak(Speak { text: said.to_string(), preset: *preset, start: true, stop: true, lead_pause: *sent }));
                        *sent = true;
                    }
                }
            }
            "synthesize-stop" => {
                if let Some((preset, buf, sent)) = streaming.take() {
                    let rest = buf.trim();
                    if !rest.is_empty() {
                        if sh.verbose {
                            eprintln!("{peer}:   last {rest:?}");
                        }
                        submit(Work::Speak(Speak { text: rest.to_string(), preset, start: true, stop: true, lead_pause: sent }));
                    }
                }
                submit(Work::Pass(Out::Event("synthesize-stopped", json!({}))));
            }
            _ => {} // other programs' events (and select-program): not ours
        }
    }
    // the client stopped sending: what it asked for is still spoken, then the writer closes
    drop(tx);
    let _ = wt.join();
    if sh.verbose {
        eprintln!("{peer}: closed");
    }
}

fn main() {
    let a = parse_args();
    let t0 = Instant::now();
    let files = load_voice(a.voice.as_deref()).unwrap_or_else(|e| {
        eprintln!("voice: {e}");
        std::process::exit(1)
    });
    let jobs = start_pipeline(&files, &a);
    // the voices this bundle carries (a probe engine reads the same bytes; dropped at once)
    let probe = webtts::Engine::new(&|n: &str| files.get(n).copied());
    if !probe.native() {
        eprintln!("voice: no native decoder (WDEC.BIN): this server does not run the KPU emulation path");
        std::process::exit(1);
    }
    let presets: Vec<(String, usize)> = PRESETS.iter().filter(|p| probe.has_preset(p.1)).map(|p| (p.0.to_string(), p.1)).collect();
    if a.melody && probe.melody.is_none() {
        eprintln!("note: this voice has no melody model (MELO.BIN): F0Net alone");
    }
    drop(probe);
    if !presets.iter().any(|p| p.1 == a.preset) {
        eprintln!("voice: no preset {} in this voice (has: {})", a.preset, presets.iter().map(|p| p.0.as_str()).collect::<Vec<_>>().join(", "));
        std::process::exit(1);
    }
    let sh = Arc::new(Shared { jobs, info: info(&presets), presets, default_preset: a.preset, chunk: a.chunk, verbose: a.verbose });
    eprintln!("glados-wyoming {}: voice loaded in {:.2} s, listening on {}", env!("CARGO_PKG_VERSION"), t0.elapsed().as_secs_f64(), a.uri);

    if let Some(addr) = a.uri.strip_prefix("tcp://") {
        let l = std::net::TcpListener::bind(addr).unwrap_or_else(|e| {
            eprintln!("{addr}: {e}");
            std::process::exit(1)
        });
        for s in l.incoming().flatten() {
            let _ = s.set_nodelay(true);
            let peer = s.peer_addr().map(|p| p.to_string()).unwrap_or_default();
            let Ok(w) = s.try_clone() else { continue };
            let sh = sh.clone();
            std::thread::spawn(move || handle(Box::new(s), Box::new(w), peer, sh));
        }
    } else if let Some(path) = a.uri.strip_prefix("unix://") {
        #[cfg(unix)]
        {
            let _ = std::fs::remove_file(path);
            let l = std::os::unix::net::UnixListener::bind(path).unwrap_or_else(|e| {
                eprintln!("{path}: {e}");
                std::process::exit(1)
            });
            for (n, s) in l.incoming().flatten().enumerate() {
                let Ok(w) = s.try_clone() else { continue };
                let sh = sh.clone();
                std::thread::spawn(move || handle(Box::new(s), Box::new(w), format!("unix#{n}"), sh));
            }
        }
        #[cfg(not(unix))]
        {
            eprintln!("{path}: unix sockets need a unix system");
            std::process::exit(1)
        }
    } else {
        usage()
    }
}

#[cfg(test)]
mod tests {
    use super::sentence_cut;
    #[test]
    fn cuts() {
        assert_eq!(sentence_cut("Hello there. How"), Some(12));
        assert_eq!(sentence_cut("Hello there."), None); // nothing after it yet
        assert_eq!(sentence_cut("Ask Dr. Smith"), None);
        assert_eq!(sentence_cut("J. R. R. Tolkien"), None);
        assert_eq!(sentence_cut("Pi is 3.14 and"), None);
        assert_eq!(sentence_cut("\"Stop!\" she said"), Some(7));
        assert_eq!(sentence_cut("One. Two! Three"), Some(9));
        assert_eq!(sentence_cut("line one\nline two"), Some(9));
        assert_eq!(sentence_cut("Wait… what"), Some("Wait…".len()));
    }
}
