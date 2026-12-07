#![no_std]
//! The on-device G2P (c/: espeak-ng's text -> phoneme core and tools/corpus/frontend.py's logic, in C): G2P.BIN's
//! files handed to the C side, which copies what it keeps into its heap (so the staging buffer is free afterwards),
//! then normalized text -> StyleTTS2 tokens. G2P.BIN (tools/k210/g2p_check.py): 'PG2P', n, then per file u32 name
//! length, name, u32 size, data, each padded to 8 bytes.
use core::ffi::c_char;

extern "C" {
    fn g2p_file(name: *const c_char, data: *const u8, n: usize);
    fn g2p_files_clear();
    fn g2p_heap(base: *mut u8, n: usize);
    fn g2p_heap_used() -> usize;
    fn g2p_init(voice: *const c_char) -> i32;
    fn g2p_frontend_init() -> i32;
    fn g2p_text(text: *const c_char, tok: *mut u16, max: i32, ipa: *mut *const c_char) -> i32;
    fn g2p_normalize_init(scratch: *mut u8, n: usize) -> i32;
    fn g2p_normalize(text: *const c_char) -> *const c_char;
    fn g2p_split(text: *const c_char) -> i32;
    fn g2p_display(text: *const c_char) -> *const c_char;
}

const MAGIC: u32 = 0x5032_4750;
const VOICE: &[u8] = b"gmw/en-US\0";
pub const MAX_TEXT: usize = 4096;

#[repr(align(16))]
struct Heap([u8; 368 << 10]);
static mut HEAP: Heap = Heap([0; 368 << 10]); // 359 KB used (espeak 302, the normalizer 57)
static mut NAMES: [u8; 512] = [0; 512];
static mut TEXT: [u8; MAX_TEXT + 1] = [0; MAX_TEXT + 1];

fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}

/// Sets the G2P up from G2P.BIN's bytes; `scratch` (64 KB or more, free again afterwards) is where the normalizer's
/// patterns compile. Returns the heap use.
pub fn init(blob: &[u8], scratch: &mut [u8]) -> usize {
    assert_eq!(u32_at(blob, 0), MAGIC as usize, "G2P.BIN magic (tools/k210/g2p_check.py --out)");
    let names = unsafe { &mut *core::ptr::addr_of_mut!(NAMES) };
    let (mut o, mut no) = (8, 0);
    for _ in 0..u32_at(blob, 4) {
        let nl = u32_at(blob, o);
        let name = &blob[o + 4..o + 4 + nl];
        o += 4 + nl.div_ceil(8) * 8;
        let size = u32_at(blob, o);
        let data = &blob[o + 4..o + 4 + size];
        o += 4 + size.div_ceil(8) * 8;
        assert!(no + nl < names.len());
        names[no..no + nl].copy_from_slice(name);
        names[no + nl] = 0;
        unsafe { g2p_file(names[no..].as_ptr() as *const c_char, data.as_ptr(), size) };
        no += nl + 1;
    }
    unsafe {
        let heap = &mut (*core::ptr::addr_of_mut!(HEAP)).0;
        g2p_heap(heap.as_mut_ptr(), heap.len());
        let r = g2p_init(VOICE.as_ptr() as *const c_char);
        assert!(r == 0, "g2p_init {r}");
        let r = g2p_frontend_init();
        assert!(r == 0, "g2p_frontend_init {r}");
        let r = g2p_normalize_init(scratch.as_mut_ptr(), scratch.len());
        assert!(r == 0, "g2p_normalize_init {r}");
        g2p_files_clear();
        g2p_heap_used()
    }
}

/// Bytes of the G2P's bump heap in use (it only grows: freeing works on the last block only).
pub fn heap_used() -> usize {
    unsafe { g2p_heap_used() }
}

/// Raw UTF-8 text -> normalize.py's spoken form (normalize_okina + normalize, nav off), or None when the device can't
/// (too long). Valid until the next call.
pub fn normalize(s: &[u8]) -> Option<&'static [u8]> {
    let buf = unsafe { &mut *core::ptr::addr_of_mut!(TEXT) };
    if s.len() > MAX_TEXT {
        return None;
    }
    buf[..s.len()].copy_from_slice(s);
    buf[s.len()] = 0;
    let p = unsafe { g2p_normalize(buf.as_ptr() as *const c_char) };
    (!p.is_null()).then(|| unsafe { core::ffi::CStr::from_ptr(p) }.to_bytes())
}

/// Raw text -> tokens: normalize, then the frontend.
pub fn tokens(s: &[u8], tok: &mut [u16]) -> Option<(usize, &'static [u8])> {
    let n = normalize(s)?;
    text(n, tok)
}

/// Raw text as the screen shows it: ASCII (the G2P's unidecode table, em dashes as "--"). Valid until the next call.
pub fn display(s: &[u8]) -> &'static [u8] {
    let buf = unsafe { &mut *core::ptr::addr_of_mut!(TEXT) };
    let n = s.len().min(MAX_TEXT);
    buf[..n].copy_from_slice(&s[..n]);
    buf[n] = 0;
    unsafe { core::ffi::CStr::from_ptr(g2p_display(buf.as_ptr() as *const c_char)) }.to_bytes()
}

/// Where to split raw text too long for one line (c/split.c): the first part's length in bytes, or None (one word).
pub fn split(s: &[u8]) -> Option<usize> {
    let buf = unsafe { &mut *core::ptr::addr_of_mut!(TEXT) };
    if s.len() > MAX_TEXT {
        return Some(MAX_TEXT / 2);
    }
    buf[..s.len()].copy_from_slice(s);
    buf[s.len()] = 0;
    let k = unsafe { g2p_split(buf.as_ptr() as *const c_char) };
    (k > 0).then_some(k as usize)
}

/// Normalized UTF-8 text -> tokens ([0] + ...): their count, or None when the line is too long for one call (the
/// caller splits it); the IPA string is returned too.
pub fn text(s: &[u8], tok: &mut [u16]) -> Option<(usize, &'static [u8])> {
    let buf = unsafe { &mut *core::ptr::addr_of_mut!(TEXT) };
    if s.len() > MAX_TEXT {
        return None;
    }
    buf[..s.len()].copy_from_slice(s);
    buf[s.len()] = 0;
    let mut ipa: *const c_char = core::ptr::null();
    let n = unsafe { g2p_text(buf.as_ptr() as *const c_char, tok.as_mut_ptr(), tok.len() as i32, &mut ipa) };
    if n < 0 {
        return None;
    }
    let ipa = unsafe { core::ffi::CStr::from_ptr(ipa) }.to_bytes();
    Some((n as usize, ipa))
}
