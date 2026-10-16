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
