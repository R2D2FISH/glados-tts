//! Playback: a CoreAudio AudioQueue (24 kHz mono int16) fed from a sample queue. Its callback runs on the queue's own
//! thread and pads with silence when the speech runs dry, so the device never stops between pieces.
use std::collections::VecDeque;
use std::sync::{Arc, Mutex};

#[derive(Default)]
struct Shared {
    q: VecDeque<i16>,
    played: u64, // samples handed to the device so far
}

pub struct Player {
    shared: Arc<Mutex<Shared>>,
    gain: f32,
    #[cfg(target_os = "macos")]
    aq: mac::Queue,
}

impl Player {
    /// gain in dB, applied to everything played
    pub fn new(sr: u32, gain_db: f32) -> Result<Player, String> {
        let shared = Arc::new(Mutex::new(Shared::default()));
        #[cfg(target_os = "macos")]
        let aq = mac::Queue::start(sr, shared.clone())?;
        #[cfg(not(target_os = "macos"))]
        {
            let _ = (sr, gain_db, shared);
            return Err("playback is macOS only here: write a file with -o".into());
        }
        #[allow(unreachable_code)]
        Ok(Player { shared, gain: 10f32.powf(gain_db / 20.0), #[cfg(target_os = "macos")] aq })
    }

    pub fn push(&self, pcm: &[i16]) {
        let mut s = self.shared.lock().unwrap();
        s.q.extend(pcm.iter().map(|&v| (v as f32 * self.gain).round().clamp(-32768.0, 32767.0) as i16));
    }

    pub fn played(&self) -> u64 {
        self.shared.lock().unwrap().played
    }

    /// samples pushed but not yet handed to the device
    pub fn pending(&self) -> usize {
        self.shared.lock().unwrap().q.len()
    }

    pub fn finish(self) {
        #[cfg(target_os = "macos")]
        {
            while self.pending() > 0 {
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
            // the buffers already with the device
            std::thread::sleep(std::time::Duration::from_millis((mac::BUFS * mac::BUF_SAMPLES * 1000 / 24_000) as u64 + 50));
            self.aq.stop();
        }
    }
}

#[cfg(target_os = "macos")]
mod mac {
    use super::Shared;
    use std::ffi::c_void;
    use std::sync::{Arc, Mutex};

    pub const BUFS: usize = 3;
    pub const BUF_SAMPLES: usize = 2048; // 85 ms

    #[repr(C)]
    struct Asbd {
        sample_rate: f64,
        format_id: u32,
        format_flags: u32,
        bytes_per_packet: u32,
        frames_per_packet: u32,
        bytes_per_frame: u32,
        channels_per_frame: u32,
        bits_per_channel: u32,
        reserved: u32,
    }

    #[repr(C)]
    struct AqBuffer {
        capacity: u32,
        data: *mut c_void,
        byte_size: u32,
        user: *mut c_void,
        packet_desc_capacity: u32,
        packet_descs: *mut c_void,
        packet_desc_count: u32,
    }

    type AqRef = *mut c_void;
    type Callback = extern "C" fn(*mut c_void, AqRef, *mut AqBuffer);

    #[link(name = "AudioToolbox", kind = "framework")]
    extern "C" {
        fn AudioQueueNewOutput(fmt: *const Asbd, cb: Callback, user: *mut c_void, run_loop: *const c_void,
                               mode: *const c_void, flags: u32, out: *mut AqRef) -> i32;
        fn AudioQueueAllocateBuffer(q: AqRef, bytes: u32, out: *mut *mut AqBuffer) -> i32;
        fn AudioQueueEnqueueBuffer(q: AqRef, b: *mut AqBuffer, n_desc: u32, descs: *const c_void) -> i32;
        fn AudioQueueStart(q: AqRef, at: *const c_void) -> i32;
        fn AudioQueueStop(q: AqRef, immediate: u8) -> i32;
        fn AudioQueueDispose(q: AqRef, immediate: u8) -> i32;
    }

    const LPCM: u32 = u32::from_be_bytes(*b"lpcm");
    const SIGNED_PACKED: u32 = 4 | 8; // kLinearPCMFormatFlagIsSignedInteger | IsPacked

    extern "C" fn fill(user: *mut c_void, q: AqRef, b: *mut AqBuffer) {
        let shared = unsafe { &*(user as *const Mutex<Shared>) };
        let b = unsafe { &mut *b };
        let out = unsafe { std::slice::from_raw_parts_mut(b.data as *mut i16, BUF_SAMPLES) };
        let mut s = shared.lock().unwrap();
        let n = s.q.len().min(BUF_SAMPLES);
        for (o, v) in out.iter_mut().zip(s.q.drain(..n)) {
            *o = v;
        }
        out[n..].fill(0);
        s.played += n as u64;
        drop(s);
        b.byte_size = (BUF_SAMPLES * 2) as u32;
        unsafe { AudioQueueEnqueueBuffer(q, b, 0, std::ptr::null()) };
    }

    pub struct Queue {
        q: AqRef,
        _shared: Arc<Mutex<Shared>>, // the callback's
    }
    unsafe impl Send for Queue {}

    impl Queue {
        pub fn start(sr: u32, shared: Arc<Mutex<Shared>>) -> Result<Queue, String> {
            let fmt = Asbd { sample_rate: sr as f64, format_id: LPCM, format_flags: SIGNED_PACKED, bytes_per_packet: 2,
                             frames_per_packet: 1, bytes_per_frame: 2, channels_per_frame: 1, bits_per_channel: 16, reserved: 0 };
            let mut q: AqRef = std::ptr::null_mut();
            let user = Arc::as_ptr(&shared) as *mut c_void;
            let e = unsafe { AudioQueueNewOutput(&fmt, fill, user, std::ptr::null(), std::ptr::null(), 0, &mut q) };
            if e != 0 {
                return Err(format!("AudioQueueNewOutput: {e}"));
            }
            for _ in 0..BUFS {
                let mut b = std::ptr::null_mut();
                let e = unsafe { AudioQueueAllocateBuffer(q, (BUF_SAMPLES * 2) as u32, &mut b) };
                if e != 0 {
                    return Err(format!("AudioQueueAllocateBuffer: {e}"));
                }
                fill(user, q, b); // primed with silence (or the first speech)
            }
            let e = unsafe { AudioQueueStart(q, std::ptr::null()) };
            if e != 0 {
                return Err(format!("AudioQueueStart: {e}"));
            }
            Ok(Queue { q, _shared: shared })
        }

        pub fn stop(&self) {
            unsafe {
                AudioQueueStop(self.q, 1);
                AudioQueueDispose(self.q, 1);
            }
        }
    }
}
