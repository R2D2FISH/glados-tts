//! Core ML from Rust through the Objective-C runtime (objc_msgSend with the exact signature per call; no crates).
//! The .mlmodel from mlspec is compiled on the Mac by Core ML itself (MLModel compileModelAtURL:) once and cached in
//! ~/Library/Caches/glados/<name>-<hash>.mlmodelc, one per T bucket (fixed shapes: see mlspec), each built the first
//! time a line needs that bucket; predictions run on the compute units asked for (the Neural Engine by default). Any
//! failure returns an error and the caller keeps the CPU path.
use std::collections::HashMap;
use std::ffi::{c_char, c_void, CStr, CString};
use std::path::{Path, PathBuf};

use crate::mlspec;

type Id = *mut c_void;
type Sel = *mut c_void;
const NIL: Id = std::ptr::null_mut();

#[link(name = "objc")]
extern "C" {
    fn objc_getClass(name: *const c_char) -> Id;
    fn sel_registerName(name: *const c_char) -> Sel;
    fn objc_msgSend();
    fn objc_autoreleasePoolPush() -> *mut c_void;
    fn objc_autoreleasePoolPop(p: *mut c_void);
}
#[link(name = "Foundation", kind = "framework")]
extern "C" {}
#[link(name = "CoreML", kind = "framework")]
extern "C" {}

fn class(n: &str) -> Id {
    let c = CString::new(n).unwrap();
    unsafe { objc_getClass(c.as_ptr()) }
}
fn sel(n: &str) -> Sel {
    let c = CString::new(n).unwrap();
    unsafe { sel_registerName(c.as_ptr()) }
}

// objc_msgSend cast to each call's signature (arm64 has no variadic shortcut)
macro_rules! send {
    ($obj:expr, $sel:expr $(, $a:expr => $t:ty)* ; $r:ty) => {{
        let f: unsafe extern "C" fn(Id, Sel $(, $t)*) -> $r = std::mem::transmute(objc_msgSend as unsafe extern "C" fn());
        f($obj, sel($sel) $(, $a)*)
    }};
}

unsafe fn nsstring(s: &str) -> Id {
    let c = CString::new(s).unwrap();
    send!(class("NSString"), "stringWithUTF8String:", c.as_ptr() => *const c_char; Id)
}

unsafe fn rust_string(ns: Id) -> String {
    if ns.is_null() {
        return String::new();
    }
    let p: *const c_char = send!(ns, "UTF8String"; *const c_char);
    if p.is_null() { String::new() } else { CStr::from_ptr(p).to_string_lossy().into_owned() }
}

unsafe fn error_text(e: Id) -> String {
    if e.is_null() { "unknown error".into() } else { rust_string(send!(e, "localizedDescription"; Id)) }
}

unsafe fn file_url(p: &Path) -> Id {
    send!(class("NSURL"), "fileURLWithPath:", nsstring(&p.to_string_lossy()) => Id; Id)
}

unsafe fn ns_shape(v: &[usize]) -> Id {
    let nums: Vec<Id> = v.iter().map(|&x| send!(class("NSNumber"), "numberWithLongLong:", x as i64 => i64; Id)).collect();
    send!(class("NSArray"), "arrayWithObjects:count:", nums.as_ptr() => *const Id, nums.len() => usize; Id)
}

const MULTIARRAY_F32: isize = 0x10000 | 32;
const MULTIARRAY_F16: isize = 0x10000 | 16;

/// An MLMultiArray over `data` (not copied: keep it alive while the array is used). Autoreleased.
unsafe fn multiarray(data: &mut [f32], shape: &[usize]) -> Result<Id, String> {
    let mut strides = vec![1usize; shape.len()];
    for i in (0..shape.len() - 1).rev() {
        strides[i] = strides[i + 1] * shape[i + 1];
    }
    let mut err = NIL;
    let a: Id = send!(class("MLMultiArray"), "alloc"; Id);
    let a: Id = send!(a, "initWithDataPointer:shape:dataType:strides:deallocator:error:",
                      data.as_mut_ptr() as *mut c_void => *mut c_void, ns_shape(shape) => Id, MULTIARRAY_F32 => isize,
                      ns_shape(&strides) => Id, NIL => Id, &mut err => *mut Id; Id);
    if a.is_null() {
        return Err(format!("MLMultiArray: {}", error_text(err)));
    }
    send!(a, "autorelease"; Id);
    Ok(a)
}

/// MLComputeUnits
#[derive(Clone, Copy)]
pub enum Units {
    Cpu = 0,
    Gpu = 1, // CPU and GPU
    All = 2,
    Ane = 3, // CPU and Neural Engine (macOS 13+)
}

impl Units {
    /// MLComputeUnits' value; anything else (glados_open's -1): no Core ML
    pub fn from_i32(v: i32) -> Option<Units> {
        [Units::Cpu, Units::Gpu, Units::All, Units::Ane].into_iter().find(|u| *u as i32 == v)
    }
}

/// One conv chain: an MLModel per T bucket, loaded on first use.
pub struct Model {
    name: String,
    wnt2: &'static [u8],
    units: Units,
    c_in: usize,
    c_out: usize,
    by_t: std::sync::Mutex<HashMap<usize, Result<Id, String>>>,
}
unsafe impl Send for Model {}
unsafe impl Sync for Model {} // by_t behind a mutex; MLModel predictions are thread-safe

/// Model::run's error for a Neural Engine / GPU shape still being compiled (background mode): use the CPU this time
pub const NOT_READY: &str = "shape not compiled yet";

fn fnv(b: &[u8]) -> u64 {
    b.iter().fold(0xcbf2_9ce4_8422_2325u64, |h, &x| (h ^ x as u64).wrapping_mul(0x100_0000_01b3))
}

fn copy_dir(from: &Path, to: &Path) -> std::io::Result<()> {
    std::fs::create_dir_all(to)?;
    for e in std::fs::read_dir(from)? {
        let e = e?;
        let dst = to.join(e.file_name());
        if e.file_type()?.is_dir() { copy_dir(&e.path(), &dst)? } else { std::fs::copy(e.path(), dst).map(|_| ())? }
    }
    Ok(())
}

fn cache_dir() -> PathBuf {
    let home = std::env::var_os("HOME").map(PathBuf::from).unwrap_or_else(std::env::temp_dir);
    home.join("Library/Caches/glados")
}

fn compile_and_load(name: &str, wnt2: &[u8], tb: usize, units: Units) -> Result<Id, String> {
    let spec = mlspec::build(wnt2, tb).ok_or("chain not mappable to Core ML")?;
    let stem = name.trim_end_matches(".BIN");
    let compiled = cache_dir().join(format!("{stem}-{tb}-{:016x}.mlmodelc", fnv(&spec.bytes)));
    unsafe {
        let pool = objc_autoreleasePoolPush();
        let r = (|| {
            if !compiled.exists() {
                let tmp = std::env::temp_dir().join(format!("glados-{stem}-{tb}-{}.mlmodel", std::process::id()));
                std::fs::write(&tmp, &spec.bytes).map_err(|e| e.to_string())?;
                let mut err = NIL;
                let url: Id = send!(class("MLModel"), "compileModelAtURL:error:", file_url(&tmp) => Id, &mut err => *mut Id; Id);
                let _ = std::fs::remove_file(&tmp);
                if url.is_null() {
                    return Err(format!("compiling {name} T={tb}: {}", error_text(err)));
                }
                let out = PathBuf::from(rust_string(send!(url, "path"; Id)));
                let part = compiled.with_extension("part");
                let _ = std::fs::remove_dir_all(&part);
                copy_dir(&out, &part).map_err(|e| format!("caching {name}: {e}"))?;
                std::fs::rename(&part, &compiled).map_err(|e| format!("caching {name}: {e}"))?;
                let _ = std::fs::remove_dir_all(&out);
            }
            let cfg: Id = send!(send!(class("MLModelConfiguration"), "alloc"; Id), "init"; Id);
            send!(cfg, "setComputeUnits:", units as isize => isize; ());
            let mut err = NIL;
            let m: Id = send!(class("MLModel"), "modelWithContentsOfURL:configuration:error:",
                              file_url(&compiled) => Id, cfg => Id, &mut err => *mut Id; Id);
            send!(cfg, "release"; ());
            if m.is_null() {
                return Err(format!("loading {name} T={tb}: {}", error_text(err)));
            }
            send!(m, "retain"; Id);
            Ok(m)
        })();
        objc_autoreleasePoolPop(pool);
        r
    }
}

impl Model {
    /// Checks that the chain maps and loads its smallest bucket (the others load when first needed). With `lazy`,
    /// a Neural Engine / GPU chain loads nothing yet (its compile can take minutes on an M1; see Ane::load).
    pub fn load(name: &str, wnt2: &'static [u8], units: Units, lazy: bool) -> Result<Model, String> {
        let spec = mlspec::build(wnt2, mlspec::BUCKETS[0]).ok_or("chain not mappable to Core ML")?;
        let m = Model { name: name.into(), wnt2, units, c_in: spec.c_in, c_out: spec.c_out, by_t: Default::default() };
        if !lazy || matches!(units, Units::Cpu) {
            m.get(mlspec::BUCKETS[0])?;
        }
        Ok(m)
    }

    /// The MLModel for bucket tb (built, compiled and cached the first time; a failure is remembered). The compile
    /// runs outside the lock, so ready() never waits for it.
    fn get(&self, tb: usize) -> Result<Id, String> {
        if let Some(r) = self.ready(tb) {
            return r;
        }
        let r = compile_and_load(&self.name, self.wnt2, tb, self.units);
        self.by_t.lock().unwrap().entry(tb).or_insert(r).clone()
    }

    /// Bucket tb's MLModel if it was loaded (or failed), without compiling anything
    fn ready(&self, tb: usize) -> Option<Result<Id, String>> {
        self.by_t.lock().unwrap().get(&tb).cloned()
    }

    /// Loads these buckets now (a prediction each, so the Neural Engine has compiled them too)
    pub fn warm(&self, buckets: &[usize]) {
        for &tb in buckets {
            let x = vec![0.0f32; self.c_in * tb];
            let _ = self.run(&x, tb, true);
        }
    }

    /// x [t][c_in] -> [t][c_out], as native::Net::run. Without `wait`, a Neural Engine / GPU shape that is not loaded
    /// yet returns NOT_READY instead of compiling (Core ML CPU shapes load in ms and always load).
    pub fn run(&self, x: &[f32], t: usize, wait: bool) -> Result<Vec<f32>, String> {
        let tb = mlspec::bucket(t).ok_or("line longer than the largest bucket")?;
        let model = if wait || matches!(self.units, Units::Cpu) {
            self.get(tb)?
        } else {
            self.ready(tb).ok_or(NOT_READY)??
        };
        let (ci, co) = (self.c_in, self.c_out);
        let mut xin = vec![0.0f32; ci * tb];
        for k in 0..t {
            for c in 0..ci {
                xin[c * tb + k] = x[k * ci + c];
            }
        }
        let mut mask = vec![0.0f32; tb];
        mask[..t].fill(1.0);
        unsafe {
            let pool = objc_autoreleasePoolPush();
            let r = (|| {
                let fx: Id = send!(class("MLFeatureValue"), "featureValueWithMultiArray:", multiarray(&mut xin, &[ci, 1, tb])? => Id; Id);
                let fm: Id = send!(class("MLFeatureValue"), "featureValueWithMultiArray:", multiarray(&mut mask, &[1, 1, tb])? => Id; Id);
                let (vals, keys) = ([fx, fm], [nsstring("x"), nsstring("mask")]);
                let dict: Id = send!(class("NSDictionary"), "dictionaryWithObjects:forKeys:count:",
                                     vals.as_ptr() => *const Id, keys.as_ptr() => *const Id, 2usize => usize; Id);
                let mut err = NIL;
                let prov: Id = send!(class("MLDictionaryFeatureProvider"), "alloc"; Id);
                let prov: Id = send!(prov, "initWithDictionary:error:", dict => Id, &mut err => *mut Id; Id);
                if prov.is_null() {
                    return Err(format!("inputs: {}", error_text(err)));
                }
                send!(prov, "autorelease"; Id);
                let out: Id = send!(model, "predictionFromFeatures:error:", prov => Id, &mut err => *mut Id; Id);
                if out.is_null() {
                    return Err(format!("prediction: {}", error_text(err)));
                }
                let fv: Id = send!(out, "featureValueForName:", nsstring("y") => Id; Id);
                let arr: Id = if fv.is_null() { NIL } else { send!(fv, "multiArrayValue"; Id) };
                if arr.is_null() {
                    return Err("no output y".into());
                }
                let dt: isize = send!(arr, "dataType"; isize);
                let strides: Id = send!(arr, "strides"; Id);
                let n: usize = send!(strides, "count"; usize);
                if n != 3 {
                    return Err(format!("output rank {n}"));
                }
                let st = |i: usize| -> usize { send!(send!(strides, "objectAtIndex:", i => usize; Id), "longLongValue"; i64) as usize };
                let (sc, sw) = (st(0), st(2));
                let p: *const c_void = send!(arr, "dataPointer"; *const c_void);
                let mut y = vec![0.0f32; t * co];
                for c in 0..co {
                    for k in 0..t {
                        let i = c * sc + k * sw;
                        y[k * co + c] = match dt {
                            MULTIARRAY_F32 => *(p as *const f32).add(i),
                            MULTIARRAY_F16 => f16_to_f32(*(p as *const u16).add(i)),
                            _ => return Err(format!("output data type {dt:#x}")),
                        };
                    }
                }
                Ok(y)
            })();
            objc_autoreleasePoolPop(pool);
            r
        }
    }
}

fn f16_to_f32(h: u16) -> f32 {
    let (s, e, m) = ((h >> 15) as u32, ((h >> 10) & 0x1f) as u32, (h & 0x3ff) as u32);
    let mag = if e == 0 {
        m as f32 * (1.0 / (1 << 24) as f32)
    } else if e == 31 {
        if m == 0 { f32::INFINITY } else { f32::NAN }
    } else {
        f32::from_bits(((e + 127 - 15) << 23) | (m << 13))
    };
    if s == 1 { -mag } else { mag }
}

/// The conv chains on Core ML, for webtts's prep (F0Net, decoder); a chain without a model stays on the CPU.
pub struct Ane {
    inner: std::sync::Arc<AneInner>,
    failed: std::sync::atomic::AtomicBool,
    background: bool,
}

struct AneInner {
    models: HashMap<String, Model>,
    to_warm: std::sync::Mutex<Vec<(String, usize)>>, // (chain, bucket) not loaded yet, popped from the end
}

impl Ane {
    /// `background` (the extension): Neural Engine / GPU shapes compile on their own background-QoS thread, and a
    /// line whose shape is not ready runs on the CPU (Rust) meanwhile; the shape it wanted is compiled next. The ANE
    /// compiler takes 0.1-0.2 s a shape on an M5 but seconds to over 10 minutes on an M1, and a request used to wait
    /// for it (a 4 s line took 239 s). Without it (the CLI), every shape compiles when first used and lines wait.
    pub fn load(files: &HashMap<String, &'static [u8]>, names: &[String], units: Units, verbose: bool, background: bool) -> Ane {
        let mut models = HashMap::new();
        for n in names {
            let Some(b) = files.get(n) else { continue };
            let t = std::time::Instant::now();
            // F0Net in fp16 (Neural Engine, GPU) drifts by up to ~0.015 on outputs of ~16, which moves notes after
            // TuneGRU's snap; on Core ML's CPU it matches the Rust net and costs < 1 ms a line. Only the decoder
            // goes to the fp16 units. GLADOS_F0_UNITS=same overrides this for A/B tests.
            let u = if n.starts_with("WF0") && !matches!(units, Units::Cpu) && std::env::var("GLADOS_F0_UNITS").as_deref() != Ok("same") {
                Units::Cpu
            } else {
                units
            };
            match Model::load(n, b, u, background) {
                Ok(m) => {
                    if verbose {
                        eprintln!("core ml: {n} ready in {:.2} s", t.elapsed().as_secs_f64());
                    }
                    models.insert(n.clone(), m);
                }
                Err(e) => eprintln!("core ml: {e}; {n} stays on the CPU"),
            }
        }
        let mut to_warm = vec![];
        let mut keys: Vec<&String> = models.keys().collect();
        keys.sort_by_key(|k| (k.as_str() != "WDEC.BIN", k.to_string()));
        // only the shapes for the Neural Engine / GPU (compiled per shape, ~0.1-0.2 s each); Core ML's CPU loads in ms
        keys.retain(|k| !matches!(models[k.as_str()].units, Units::Cpu));
        for &tb in mlspec::BUCKETS.iter().rev() {
            for k in &keys {
                to_warm.push(((*k).clone(), tb)); // popped from the end: smallest buckets, decoder first
            }
        }
        let inner = std::sync::Arc::new(AneInner { models, to_warm: std::sync::Mutex::new(to_warm) });
        if background && !inner.to_warm.lock().unwrap().is_empty() {
            let w = inner.clone();
            let _ = std::thread::Builder::new().name("glados-coreml-compile".into()).spawn(move || {
                crate::ffi::set_qos(crate::ffi::QOS_BACKGROUND);
                while w.warm_one(verbose) {}
            });
        }
        Ane { inner, failed: false.into(), background }
    }

    pub fn len(&self) -> usize {
        self.inner.models.len()
    }
}

impl AneInner {
    fn warm_one(&self, verbose: bool) -> bool {
        let Some((n, tb)) = self.to_warm.lock().unwrap().pop() else { return false };
        if let Some(m) = self.models.get(&n) {
            let t = std::time::Instant::now();
            m.warm(&[tb]);
            if verbose {
                eprintln!("core ml: {n} T={tb} warm in {:.2} s", t.elapsed().as_secs_f64());
            }
        }
        true
    }
}

impl webtts::Accel for Ane {
    fn warm(&self) -> bool {
        !self.background && self.inner.warm_one(false) // background mode: the compile thread does it
    }

    fn run(&self, file: &str, x: &[f32], t: usize) -> Option<Vec<f32>> {
        let m = self.inner.models.get(file)?;
        match m.run(x, t, !self.background) {
            Ok(y) => Some(y),
            Err(e) if e == NOT_READY => {
                // compile this shape next (it is still queued unless the compile thread is on it right now)
                if let Some(tb) = mlspec::bucket(t) {
                    let mut q = self.inner.to_warm.lock().unwrap();
                    if let Some(i) = q.iter().position(|(n, b)| n == file && *b == tb) {
                        let job = q.remove(i);
                        q.push(job);
                    }
                }
                None
            }
            Err(e) => {
                if !self.failed.swap(true, std::sync::atomic::Ordering::Relaxed) {
                    eprintln!("core ml: {file}: {e}; the CPU takes over for such lines");
                }
                None
            }
        }
    }
}
