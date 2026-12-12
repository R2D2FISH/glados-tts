//! C API for the macOS system-voice extension (GladosVoice/Extension, glados.h). One worker thread per voice
//! instance prepares and renders pieces into a sample queue; the audio unit's render block drains it with
//! glados_read, which never blocks (it returns no samples if the worker holds the lock this instant).
//!
//! Energy (measured on an M5, RESULTS.md): the first piece of a request runs at once on the fast cores and its samples
//! are queued as they become final (render_into), for first audio in well under 100 ms; every later piece runs at
//! background QoS (efficiency cores) and starts only when the queue is down to the measured worst-case cost of a piece
//! (Sched). That is ~3.5x less CPU energy than rendering everything at once. If the player ever finds the queue empty,
//! the next piece goes back to the fast cores and the margin doubles. While idle, the worker loads the Core ML shapes
//! (buckets) one at a time, so a first long line does not wait for one.
//!
//!   glados_open(voice.bin path, units) -> handle (NULL on failure); units: -1 Rust only, else MLComputeUnits
//!                                         (0 CPU, 1 CPU+GPU, 2 all, 3 CPU+Neural Engine)
//!   glados_speak(h, utf8 text, preset)  -> replaces whatever was being spoken; preset = F0Net cluster (0 sarcasm,
//!                                         1 deadpan, 2 announcer, 4 taunt, 5 rant)
//!   glados_read(h, float *out, n, int *done) -> samples written (24 kHz mono, -1..1); *done = 1 once the request
//!                                         is spoken and drained (and before the first request)
//!   glados_set_realtime(h, on)          -> the player pulls ahead of playback: pace by the wall clock instead
//!   glados_cancel(h), glados_close(h), glados_sample_rate()
use std::collections::VecDeque;
use std::ffi::{c_char, CStr};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{channel, Sender, TryRecvError};
use std::sync::{Arc, Mutex, Once};

use crate::voice;

const PAUSE: usize = webtts::SR * 15 / 100; // between pieces

struct Out {
    q: VecDeque<f32>,
    gen: u64,
    done: bool,
    started: bool, // samples of this request were queued
    starved: bool, // the player ran dry mid-request (read by the scheduler)
    emitted: usize, // samples queued for this request (pauses included)
    t_first: Option<std::time::Instant>, // when the player took this request's first samples
    realtime: bool, // glados_set_realtime: the player may pull ahead; its playhead is estimated from the wall clock
}

impl Out {
    /// Samples queued that the listener has not heard yet: the queue itself, or, for a player that pulls ahead of
    /// playback (macOS's speech service takes a whole utterance at ~35x real time), what was produced beyond the
    /// wall-clock playhead.
    fn ahead(&self) -> usize {
        match (self.realtime, self.t_first) {
            (true, Some(t)) => self.emitted.saturating_sub((t.elapsed().as_secs_f64() * webtts::SR as f64) as usize),
            _ => self.q.len(),
        }
    }
}

struct Shared {
    out: Mutex<Out>,
    gen: AtomicU64, // the current request; a worker piece of an older one is dropped
}

enum Job {
    Speak { text: String, preset: usize, gen: u64 },
    Quit,
}

pub struct Synth {
    shared: Arc<Shared>,
    tx: Sender<Job>,
    worker: Option<std::thread::JoinHandle<()>>,
}

// QoS classes (sys/qos.h)
const QOS_USER_INTERACTIVE: u32 = 0x21;
pub(crate) const QOS_BACKGROUND: u32 = 0x09;
extern "C" {
    fn pthread_set_qos_class_self_np(qos: u32, rel: i32) -> i32;
}
pub(crate) fn set_qos(q: u32) {
    #[cfg(target_os = "macos")]
    unsafe {
        pthread_set_qos_class_self_np(q, 0);
    }
    #[cfg(not(target_os = "macos"))]
    let _ = q;
}

static G2P_INIT: Once = Once::new();
static G2P_LOCK: Mutex<()> = Mutex::new(()); // the G2P's state is global: one piece at a time per process

fn worker(files: voice::Files, units: i32, shared: Arc<Shared>, rx: std::sync::mpsc::Receiver<Job>) {
    let get = |n: &str| files.get(n).copied();
    let mut eng = webtts::Engine::new(&get);
    #[cfg(target_os = "macos")]
    if let Some(u) = crate::coreml::Units::from_i32(units) {
        let mut names = vec!["WDEC.BIN".to_string()];
        for (_, c) in voice::PRESETS {
            names.push(format!("WF0P{c}.BIN"));
            names.push(format!("WF0L{c}.BIN"));
        }
        let ane = crate::coreml::Ane::load(&files, &names, u, false, true);
        if ane.len() > 0 {
            eng.accel = Some(Box::new(ane));
        }
    }
    #[cfg(not(target_os = "macos"))]
    let _ = units;
    G2P_INIT.call_once(|| {
        let mut scratch = vec![0u8; 64 << 10];
        g2p::init(files["G2P.BIN"], &mut scratch);
    });
    let current = |gen: u64| shared.gen.load(Ordering::SeqCst) == gen;
    // GLADOS_SCHED=sprint: every piece at once on the fast cores (the old behaviour; for energy A/B tests)
    let sprint = std::env::var("GLADOS_SCHED").as_deref() == Ok("sprint");
    let mut sch = Sched::new();
    let mut warming = eng.accel.is_some();
    loop {
        // idle: prepare the Core ML shapes one at a time (background QoS) while nothing is asked
        let job = match rx.try_recv() {
            Ok(j) => j,
            Err(TryRecvError::Disconnected) => return,
            Err(TryRecvError::Empty) if warming => {
                set_qos(QOS_BACKGROUND);
                warming = eng.accel.as_ref().is_some_and(|a| a.warm());
                continue;
            }
            Err(TryRecvError::Empty) => match rx.recv() {
                Ok(j) => j,
                Err(_) => return,
            },
        };
        let Job::Speak { text, preset, gen } = job else { return };
        if !current(gen) {
            continue;
        }
        let preset = if eng.has_preset(preset) { preset } else { voice::PRESETS[0].1 };
        let mut first = true;
        'text: for para in text.lines().map(str::trim).filter(|l| !l.is_empty()) {
            let mut st = webtts::Stream::new(para.as_bytes());
            loop {
                // the first piece of a request: at once, on the fast cores. Later pieces: on the efficiency cores,
                // started as late as the measured cost of a worst-case piece (x SAFETY, + margin) allows.
                let fast = first || sprint || {
                    let mut starved = false;
                    loop {
                        let (q, s) = {
                            let mut o = shared.out.lock().unwrap();
                            (o.ahead(), std::mem::take(&mut o.starved))
                        };
                        starved |= s;
                        let need = sch.lead_samples();
                        if !current(gen) || q <= need {
                            break;
                        }
                        let ms = ((q - need) * 1000 / webtts::SR).clamp(5, 50);
                        std::thread::sleep(std::time::Duration::from_millis(ms as u64));
                    }
                    sch.starved(starved) // the player ran dry since the last piece: this one on the fast cores
                };
                if !current(gen) {
                    break 'text;
                }
                set_qos(if fast { QOS_USER_INTERACTIVE } else { QOS_BACKGROUND });
                let t = std::time::Instant::now();
                let p = {
                    let _g = G2P_LOCK.lock().unwrap();
                    st.next(&mut eng, preset)
                };
                let Some(p) = p else { break };
                // hand the samples to the queue as they become final (the first ones within a few ms)
                let (mut pause, mut n, mut stale) = (!first, 0usize, false);
                eng.render_into(&p, &mut |c| {
                    if stale {
                        return;
                    }
                    let mut o = shared.out.lock().unwrap();
                    if o.gen != gen {
                        stale = true;
                        return;
                    }
                    if pause {
                        o.q.extend(std::iter::repeat_n(0.0, PAUSE));
                        o.emitted += PAUSE;
                        pause = false;
                    }
                    o.q.extend(c.iter().map(|&v| v as f32 / 32768.0));
                    o.emitted += c.len();
                    o.started = true;
                    n += c.len();
                });
                if stale {
                    break 'text;
                }
                sch.measured(fast, t.elapsed().as_secs_f64() * 1e3, n as f64 / webtts::SR as f64);
                first = false;
            }
        }
        let mut o = shared.out.lock().unwrap();
        if o.gen == gen {
            o.done = true;
        }
    }
}

/// When to start the next piece: the cost of a piece measured on this machine, in ms of work per second of audio, on
/// the fast cores (the first piece of a request) and on the efficiency cores (the rest).
struct Sched {
    rate_fast: f64,
    rate_eff: f64,
    margin_ms: f64,
}

const MAX_PIECE_S: f64 = 9.4; // webtts MAX_FRAMES (880) * HOP / SR: the longest piece
const SAFETY: f64 = 3.0;
const MARGIN_MS: f64 = 300.0;

impl Sched {
    fn new() -> Sched {
        // starting guesses (M5, measured): ~10 ms/s fast, ~40 ms/s efficiency; corrected after every piece
        Sched { rate_fast: 15.0, rate_eff: 60.0, margin_ms: MARGIN_MS }
    }

    /// Start the next piece once no more than this is queued.
    fn lead_samples(&self) -> usize {
        let ms = SAFETY * self.rate_eff * MAX_PIECE_S + self.margin_ms;
        (ms * webtts::SR as f64 / 1000.0) as usize
    }

    /// A piece took `ms` for `audio_s` of speech: rises at once, decays slowly.
    fn measured(&mut self, fast: bool, ms: f64, audio_s: f64) {
        if audio_s < 0.2 {
            return;
        }
        let r = if fast { &mut self.rate_fast } else { &mut self.rate_eff };
        let m = ms / audio_s;
        *r = if m > *r { m } else { 0.8 * *r + 0.2 * m };
    }

    /// Whether the next piece should go to the fast cores: yes after the player ran dry (and the margin doubles).
    fn starved(&mut self, s: bool) -> bool {
        self.margin_ms = if s { (self.margin_ms * 2.0).min(4000.0) } else { (self.margin_ms * 0.9).max(MARGIN_MS) };
        s
    }
}

impl Synth {
    pub fn open(path: &str, units: i32) -> Result<Synth, String> {
        let files = voice::load_voice(Some(path))?;
        let shared = Arc::new(Shared { out: Mutex::new(Out { q: VecDeque::new(), gen: 0, done: true, started: false, starved: false, emitted: 0, t_first: None, realtime: false }), gen: AtomicU64::new(0) });
        let (tx, rx) = channel();
        let sh = shared.clone();
        let worker = std::thread::Builder::new().name("glados".into()).spawn(move || worker(files, units, sh, rx))
            .map_err(|e| e.to_string())?;
        Ok(Synth { shared, tx, worker: Some(worker) })
    }

    pub fn speak(&self, text: &str, preset: usize) {
        let gen = self.shared.gen.fetch_add(1, Ordering::SeqCst) + 1;
        {
            let mut o = self.shared.out.lock().unwrap();
            o.q.clear();
            o.gen = gen;
            o.done = false;
            o.started = false;
            o.starved = false;
            o.emitted = 0;
            o.t_first = None;
        }
        let _ = self.tx.send(Job::Speak { text: text.to_string(), preset, gen });
    }

    pub fn cancel(&self) {
        let gen = self.shared.gen.fetch_add(1, Ordering::SeqCst) + 1;
        let mut o = self.shared.out.lock().unwrap();
        o.q.clear();
        o.gen = gen;
        o.done = true;
    }

    /// Never blocks: (samples written, done)
    pub fn read(&self, out: &mut [f32]) -> (usize, bool) {
        let Ok(mut o) = self.shared.out.try_lock() else { return (0, false) };
        let n = o.q.len().min(out.len());
        if n > 0 && o.t_first.is_none() {
            o.t_first = Some(std::time::Instant::now());
        }
        if n < out.len() && o.started && !o.done && (!o.realtime || o.ahead() == 0) {
            o.starved = true;
        }
        for (d, s) in out.iter_mut().zip(o.q.drain(..n)) {
            *d = s;
        }
        (n, o.q.is_empty() && o.done)
    }
}

impl Drop for Synth {
    fn drop(&mut self) {
        self.cancel();
        let _ = self.tx.send(Job::Quit);
        if let Some(w) = self.worker.take() {
            let _ = w.join();
        }
    }
}

// ---- C ----
#[no_mangle]
pub extern "C" fn glados_open(path: *const c_char, units: i32) -> *mut Synth {
    if path.is_null() {
        return std::ptr::null_mut();
    }
    let path = unsafe { CStr::from_ptr(path) }.to_string_lossy().into_owned();
    match Synth::open(&path, units) {
        Ok(s) => Box::into_raw(Box::new(s)),
        Err(e) => {
            eprintln!("glados: {e}");
            std::ptr::null_mut()
        }
    }
}

#[no_mangle]
pub extern "C" fn glados_speak(s: *mut Synth, text: *const c_char, preset: i32) {
    if s.is_null() || text.is_null() {
        return;
    }
    let text = unsafe { CStr::from_ptr(text) }.to_string_lossy();
    unsafe { &*s }.speak(&text, preset.max(0) as usize);
}

#[no_mangle]
pub extern "C" fn glados_read(s: *mut Synth, out: *mut f32, n: usize, done: *mut i32) -> usize {
    if s.is_null() || out.is_null() {
        return 0;
    }
    let (k, d) = unsafe { &*s }.read(unsafe { std::slice::from_raw_parts_mut(out, n) });
    if !done.is_null() {
        unsafe { *done = d as i32 };
    }
    k
}

/// on != 0: the player pulls ahead of playback (the macOS speech service does), so pace by the wall clock.
#[no_mangle]
pub extern "C" fn glados_set_realtime(s: *mut Synth, on: i32) {
    if !s.is_null() {
        unsafe { &*s }.shared.out.lock().unwrap().realtime = on != 0;
    }
}

#[no_mangle]
pub extern "C" fn glados_cancel(s: *mut Synth) {
    if !s.is_null() {
        unsafe { &*s }.cancel();
    }
}

#[no_mangle]
pub extern "C" fn glados_close(s: *mut Synth) {
    if !s.is_null() {
        drop(unsafe { Box::from_raw(s) });
    }
}

#[no_mangle]
pub extern "C" fn glados_sample_rate() -> i32 {
    webtts::SR as i32
}
