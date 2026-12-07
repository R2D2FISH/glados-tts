//! C API for the macOS system-voice extension (GladosVoice/Extension, glados.h). One worker thread per voice
//! instance prepares and renders pieces into a sample queue; the audio unit's render block drains it with
//! glados_read, which never blocks (it returns no samples if the worker holds the lock this instant).
//!
//!   glados_open(voice.bin path, units) -> handle (NULL on failure); units: -1 Rust only, else MLComputeUnits
//!                                         (0 CPU, 1 CPU+GPU, 2 all, 3 CPU+Neural Engine)
//!   glados_speak(h, utf8 text, preset)  -> replaces whatever was being spoken; preset = F0Net cluster (0 sarcasm,
//!                                         1 deadpan, 2 announcer, 4 taunt, 5 rant)
//!   glados_read(h, float *out, n, int *done) -> samples written (24 kHz mono, -1..1); *done = 1 once the request
//!                                         is spoken and drained (and before the first request)
//!   glados_cancel(h), glados_close(h), glados_sample_rate()
use std::collections::VecDeque;
use std::ffi::{c_char, CStr};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{channel, Sender};
use std::sync::{Arc, Mutex, Once};

use crate::voice;

const PAUSE: usize = webtts::SR * 15 / 100; // between pieces
const AHEAD: usize = webtts::SR * 30; // the worker waits while this much is queued

struct Out {
    q: VecDeque<f32>,
    gen: u64,
    done: bool,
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
        let ane = crate::coreml::Ane::load(&files, &names, u, false);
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
    for job in rx {
        let Job::Speak { text, preset, gen } = job else { return };
        if !current(gen) {
            continue;
        }
        let preset = if eng.has_preset(preset) { preset } else { voice::PRESETS[0].1 };
        let mut first = true;
        'text: for para in text.lines().map(str::trim).filter(|l| !l.is_empty()) {
            let mut st = webtts::Stream::new(para.as_bytes());
            loop {
                if !current(gen) {
                    break 'text;
                }
                let p = {
                    let _g = G2P_LOCK.lock().unwrap();
                    st.next(&mut eng, preset)
                };
                let Some(p) = p else { break };
                let pcm = eng.render(&p);
                // wait for room (the system pulls in real time; a long text needs no more than this ahead)
                while current(gen) && shared.out.lock().unwrap().q.len() > AHEAD {
                    std::thread::sleep(std::time::Duration::from_millis(50));
                }
                let mut o = shared.out.lock().unwrap();
                if o.gen != gen {
                    break 'text;
                }
                if !first {
                    o.q.extend(std::iter::repeat_n(0.0, PAUSE));
                }
                first = false;
                o.q.extend(pcm.iter().map(|&v| v as f32 / 32768.0));
            }
        }
        let mut o = shared.out.lock().unwrap();
        if o.gen == gen {
            o.done = true;
        }
    }
}

impl Synth {
    pub fn open(path: &str, units: i32) -> Result<Synth, String> {
        let files = voice::load_voice(Some(path))?;
        let shared = Arc::new(Shared { out: Mutex::new(Out { q: VecDeque::new(), gen: 0, done: true }), gen: AtomicU64::new(0) });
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
