//! SHA-256 accelerator. The message length must be known up front (block count register).
//! TODO(DMA): feed `data_in` from the DMAC (function_reg_1.dma_en) instead of the polled FIFO.
use crate::pac;

fn regs() -> &'static pac::sha256::RegisterBlock {
    unsafe { &*pac::Sha256::ptr() }
}

pub struct Sha256 {
    buf: [u8; 64],
    fill: usize,
    total: u64,
}

impl Sha256 {
    pub fn new(total_len: usize) -> Self {
        let s = unsafe { &*pac::Sysctl::ptr() };
        s.clk_en_peri().modify(|_, w| w.sha_clk_en().set_bit());
        s.peri_reset().modify(|_, w| w.sha_reset().set_bit());
        crate::delay_us(10);
        s.peri_reset().modify(|_, w| w.sha_reset().clear_bit());
        let r = regs();
        r.num_reg().write(|w| unsafe { w.data_cnt().bits(((total_len + 64 + 8) / 64) as u16) });
        r.function_reg_1().modify(|_, w| w.dma_en().clear_bit());
        r.function_reg_0().modify(|_, w| w.endian().set_bit().en().set_bit());
        Self { buf: [0; 64], fill: 0, total: 0 }
    }

    fn push_block(&mut self) {
        let r = regs();
        for i in 0..16 {
            let w = u32::from_le_bytes(self.buf[4 * i..4 * i + 4].try_into().unwrap());
            while r.function_reg_1().read().fifo_in_full().bit() {}
            r.data_in().write(|x| unsafe { x.bits(w) });
        }
        self.fill = 0;
    }

    pub fn update(&mut self, mut data: &[u8]) {
        self.total += data.len() as u64;
        while !data.is_empty() {
            let n = (64 - self.fill).min(data.len());
            self.buf[self.fill..self.fill + n].copy_from_slice(&data[..n]);
            self.fill += n;
            data = &data[n..];
            if self.fill == 64 {
                self.push_block();
            }
        }
    }

    pub fn finish(mut self) -> [u8; 32] {
        let bits = (self.total * 8).to_be_bytes();
        let mut pad = [0u8; 72];
        pad[0] = 0x80;
        let pad_len = if self.fill < 56 { 56 - self.fill } else { 120 - self.fill };
        let total = self.total;
        self.update(&pad[..pad_len]);
        self.update(&bits);
        self.total = total;
        let r = regs();
        while !r.function_reg_0().read().en().bit() {}
        let mut out = [0u8; 32];
        for i in 0..8 {
            out[4 * i..4 * i + 4].copy_from_slice(&r.result(7 - i).read().bits().to_le_bytes());
        }
        out
    }
}
