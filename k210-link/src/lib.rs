//! Host link protocol over UARTHS. Little-endian frames, stop-and-wait.
//!
//! request : 5A A5 | cmd u8 | 0 u8 | addr u32 | len u32 | crc32(payload) u32 | payload[len]
//! response: A5 5A | status u8 | cmd u8 | value u32 | len u32 | crc32(payload) u32 | payload[len]
//!
//! Commands handled here (memory access is raw: the host must keep off the running image):
//! PING -> value = VERSION; BAUD (addr = new rate, reply goes out at the old rate); WRITE addr/len;
//! READ addr/len -> payload; CRC addr/len -> value; JUMP addr (reply, then `fence.i` and jump).
//! Other command numbers go to the caller's handler.
#![no_std]

use k210::uarths;

pub const VERSION: u32 = 0x4c4b_0001; // "KL" v1
pub const PING: u8 = 0;
pub const WRITE: u8 = 1;
pub const READ: u8 = 2;
pub const JUMP: u8 = 3;
pub const BAUD: u8 = 4;
pub const CRC: u8 = 5;

pub const OK: u8 = 0;
pub const BAD_CRC: u8 = 1;
pub const BAD_CMD: u8 = 2;
pub const BAD_FRAME: u8 = 3;

static mut TABLE: [u32; 256] = [0; 256];

pub fn crc_init() {
    for i in 0..256u32 {
        let mut c = i;
        for _ in 0..8 {
            c = if c & 1 != 0 { 0xEDB8_8320 ^ (c >> 1) } else { c >> 1 };
        }
        unsafe { TABLE[i as usize] = c };
    }
}

#[inline(always)]
fn crc_step(c: u32, b: u8) -> u32 {
    unsafe { TABLE[((c ^ b as u32) & 0xff) as usize] ^ (c >> 8) }
}

pub fn crc32(data: &[u8]) -> u32 {
    !data.iter().fold(!0u32, |c, &b| crc_step(c, b))
}

/// Blocking byte read with a timeout in CPU cycles (None on timeout; u64::MAX waits forever).
fn rx(timeout: u64) -> Option<u8> {
    let end = k210::cycles().saturating_add(timeout);
    loop {
        if let Some(b) = uarths::getc() {
            return Some(b);
        }
        if k210::cycles() > end {
            return None;
        }
    }
}

fn rx_u32(t: u64) -> Option<u32> {
    let mut v = 0u32;
    for i in 0..4 {
        v |= (rx(t)? as u32) << (8 * i);
    }
    Some(v)
}

pub struct Request {
    pub cmd: u8,
    pub addr: u32,
    pub len: u32,
}

pub fn reply(status: u8, cmd: u8, value: u32, payload: &[u8]) {
    uarths::write(&[0xA5, 0x5A, status, cmd]);
    uarths::write(&value.to_le_bytes());
    uarths::write(&(payload.len() as u32).to_le_bytes());
    uarths::write(&crc32(payload).to_le_bytes());
    uarths::write(payload);
}

/// Wait for the next request header. Payload bytes (for WRITE and custom commands) are streamed into
/// `sink(addr, len)` -> destination slice, and CRC-checked; returns None if the frame was bad (already replied).
pub fn next_request<'a>(sink: impl FnOnce(&Request) -> Option<&'a mut [u8]>) -> Option<Request> {
    // sync on 5A A5
    let mut prev = 0u8;
    loop {
        let b = rx(u64::MAX)?;
        if prev == 0x5A && b == 0xA5 {
            break;
        }
        prev = b;
    }
    let t = k210::sysctl::cpu_hz() as u64 / 10; // 100 ms per byte max
    let cmd = rx(t)?;
    let _ = rx(t)?;
    let (addr, len, crc) = (rx_u32(t)?, rx_u32(t)?, rx_u32(t)?);
    let req = Request { cmd, addr, len };
    if cmd == WRITE || cmd >= 0x10 {
        let mut c = !0u32;
        match sink(&req) {
            Some(dst) if dst.len() as u32 == len => {
                for d in dst.iter_mut() {
                    let Some(b) = rx(t) else { reply(BAD_FRAME, cmd, 0, &[]); return None };
                    *d = b;
                    c = crc_step(c, b);
                }
            }
            _ => {
                for _ in 0..len {
                    let Some(b) = rx(t) else { break };
                    c = crc_step(c, b);
                }
                reply(BAD_FRAME, cmd, 0, &[]);
                return None;
            }
        }
        if !c != crc {
            reply(BAD_CRC, cmd, !c, &[]);
            return None;
        }
    }
    Some(req)
}

/// Switch UARTHS to `baud` after the reply has left the FIFO.
pub fn switch_baud(baud: u32) {
    uarths::flush();
    k210::delay_us(2000);
    uarths::init(baud);
}

/// Serve the memory commands forever (boot2). Never returns: JUMP transfers control.
pub fn serve_memory() -> ! {
    loop {
        let Some(req) = next_request(|r| Some(unsafe { core::slice::from_raw_parts_mut(r.addr as usize as *mut u8, r.len as usize) })) else {
            continue;
        };
        let mem = unsafe { core::slice::from_raw_parts(req.addr as usize as *const u8, req.len as usize) };
        match req.cmd {
            PING => reply(OK, PING, VERSION, &[]),
            WRITE => reply(OK, WRITE, req.len, &[]),
            READ => reply(OK, READ, 0, mem),
            CRC => reply(OK, CRC, crc32(mem), &[]),
            BAUD => {
                reply(OK, BAUD, req.addr, &[]);
                switch_baud(req.addr);
            }
            JUMP => {
                reply(OK, JUMP, req.addr, &[]);
                uarths::flush();
                unsafe {
                    core::arch::asm!("fence.i", "jr {0}", in(reg) req.addr as usize, options(noreturn));
                }
            }
            c => reply(BAD_CMD, c, 0, &[]),
        }
    }
}
