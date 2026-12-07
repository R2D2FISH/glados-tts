#![no_std]
//! The pieces of the `k210` crate that ttsrun's shared modules (maps.rs) use, for webtts off the board: the AI SRAM
//! layout (copied from k210/src/kpu.rs) over a plain 2 MiB array instead of the hardware's.
pub mod kpu {
    pub const AI_RAM_LINES: usize = 32768;

    #[repr(C, align(64))]
    pub struct AiRam(pub [u8; AI_RAM_LINES * 64]);
    pub static mut AI_RAM: AiRam = AiRam([0; AI_RAM_LINES * 64]);

    pub const fn layout(w: usize) -> (usize, usize, usize) {
        if w <= 16 {
            (4, 1, 16)
        } else if w <= 32 {
            (2, 1, 32)
        } else {
            (1, w.div_ceil(64), 64)
        }
    }

    pub const fn map_lines(c: usize, h: usize, w: usize) -> usize {
        let (g, row_len, _) = layout(w);
        let per = if c < g { c } else { g };
        row_len * h * c.div_ceil(per)
    }

    pub const fn offset(c: usize, y: usize, x: usize, h: usize, w: usize) -> usize {
        let (g, row_len, pitch) = layout(w);
        (c / g) * row_len * h * 64 + (c % g) * pitch + y * row_len * 64 + x
    }

    pub fn with_height(words: &[u64; 12], h: usize) -> [u64; 12] {
        let mut w = *words;
        let h = h as u64;
        let wid = (w[3] & 0x3ff) + 1;
        let c_out = ((w[2] >> 32) & 0x3ff) + 1;
        let (rl_in, rl_out) = ((w[7] >> 16) & 0xf, (w[8] >> 16) & 0xf);
        w[3] = (w[3] & !(0x1ff << 10) & !(0x1ff << 42)) | (h - 1) << 10 | (h - 1) << 42;
        w[7] = (w[7] & !0x7fff) | rl_in * h;
        w[8] = (w[8] & !0x7fff) | rl_out * h;
        w[11] = (w[11] & 0xffff) | (wid * h - 1) << 16 | (wid * h * c_out - 1) << 32;
        w
    }

    pub fn line_ptr(line: usize) -> *mut u8 {
        assert!(line < AI_RAM_LINES);
        unsafe { (*core::ptr::addr_of_mut!(AI_RAM)).0.as_mut_ptr().add(line * 64) }
    }
}
