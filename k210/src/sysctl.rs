//! Clock tree readout (the boot ROM, MaixPy or we may have changed the PLLs).
use crate::pac;

pub const IN0_HZ: u32 = 26_000_000;

fn sysctl() -> &'static pac::sysctl::RegisterBlock {
    unsafe { &*pac::Sysctl::ptr() }
}

/// PLL0 output: IN0 * (clkf + 1) / ((clkr + 1) * (clkod + 1)).
pub fn pll0_hz() -> u32 {
    let p = sysctl().pll0().read();
    if p.bypass().bit() {
        return IN0_HZ;
    }
    let (r, f, od) = (p.clkr().bits() as u64 + 1, p.clkf().bits() as u64 + 1, p.clkod().bits() as u64 + 1);
    (IN0_HZ as u64 * f / (r * od)) as u32
}

/// CPU / ACLK: IN0, or PLL0 / (2 << aclk_divider_sel).
pub fn cpu_hz() -> u32 {
    let s = sysctl().clk_sel0().read();
    if !s.aclk_sel().bit() {
        IN0_HZ
    } else {
        pll0_hz() / (2 << s.aclk_divider_sel().bits())
    }
}

/// PLL2 output (audio clock source).
pub fn pll2_hz() -> u32 {
    let p = sysctl().pll2().read();
    if p.bypass().bit() || !p.out_en().bit() {
        return if p.bypass().bit() { IN0_HZ } else { 0 };
    }
    let (r, f, od) = (p.clkr().bits() as u64 + 1, p.clkf().bits() as u64 + 1, p.clkod().bits() as u64 + 1);
    (IN0_HZ as u64 * f / (r * od)) as u32
}

/// PLL2 = IN0 26 MHz * 17 / 9 = 49.111 MHz (VCO 442 MHz): 0.08 % under 1024 * 48 kHz, so I2S rates
/// 16 / 24 / 48 kHz divide evenly (sclk = PLL2 / ((th + 1) * 2), 64 sclk per stereo frame).
pub fn pll2_audio() -> u32 {
    let s = sysctl();
    s.pll2().modify(|_, w| w.out_en().clear_bit().pwrd().clear_bit());
    s.pll2().modify(|_, w| unsafe {
        w.ckin_sel().bits(0).clkr().bits(0).clkf().bits(16).clkod().bits(8).bwadj().bits(16).bypass().clear_bit()
    });
    s.pll2().modify(|_, w| w.pwrd().set_bit());
    crate::delay_us(1);
    s.pll2().modify(|_, w| w.reset().clear_bit());
    s.pll2().modify(|_, w| w.reset().set_bit());
    crate::delay_us(1);
    s.pll2().modify(|_, w| w.reset().clear_bit());
    while s.pll_lock().read().pll_lock2().bits() & 1 == 0 {
        s.pll_lock().modify(|_, w| w.pll_slip_clear2().set_bit());
    }
    s.pll2().modify(|_, w| w.out_en().set_bit());
    pll2_hz()
}

/// PLL1 = IN0 26 MHz * 46 / 3 = 398.67 MHz (VCO 1196 MHz): the KPU clock (MaixPy uses the same).
/// The boot ROM leaves PLL1 off, and KPU register accesses stall without it.
pub fn pll1_kpu() -> u32 {
    let s = sysctl();
    s.pll1().modify(|_, w| w.out_en().clear_bit().pwrd().clear_bit());
    s.pll1().modify(|_, w| unsafe { w.clkr().bits(0).clkf().bits(45).clkod().bits(2).bwadj().bits(45).bypass().clear_bit() });
    s.pll1().modify(|_, w| w.pwrd().set_bit());
    crate::delay_us(1);
    s.pll1().modify(|_, w| w.reset().clear_bit());
    s.pll1().modify(|_, w| w.reset().set_bit());
    crate::delay_us(1);
    s.pll1().modify(|_, w| w.reset().clear_bit());
    while s.pll_lock().read().pll_lock1().bits() & 1 == 0 {
        s.pll_lock().modify(|_, w| w.pll_slip_clear1().set_bit());
    }
    s.pll1().modify(|_, w| w.out_en().set_bit());
    let p = s.pll1().read();
    (IN0_HZ as u64 * (p.clkf().bits() as u64 + 1) / ((p.clkr().bits() as u64 + 1) * (p.clkod().bits() as u64 + 1))) as u32
}
