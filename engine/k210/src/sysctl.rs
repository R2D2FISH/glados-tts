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
    // PLL1 (like PLL2) is locked when bit 0 reads 1 (SDK sysctl_pll_is_lock: only PLL0 needs both
    // bits). Bit 1 comes and goes for a while after the relock, and waiting for it as well could spin
    // forever, clearing the slip each time: half the boots of a 3.7 MB image hung here (boottest)
    while s.pll_lock().read().pll_lock1().bits() & 1 == 0 {
        s.pll_lock().modify(|_, w| w.pll_slip_clear1().set_bit());
    }
    s.pll1().modify(|_, w| w.out_en().set_bit());
    let p = s.pll1().read();
    (IN0_HZ as u64 * (p.clkf().bits() as u64 + 1) / ((p.clkr().bits() as u64 + 1) * (p.clkod().bits() as u64 + 1))) as u32
}

// ---------------------------------------------------------------- CPU clock control

use core::sync::atomic::{AtomicUsize, Ordering};

const HOOK_SLOTS: usize = 8;
static HOOKS: [AtomicUsize; HOOK_SLOTS] = [const { AtomicUsize::new(0) }; HOOK_SLOTS];

/// Run `f(new_cpu_hz)` after every `set_cpu_hz`, for clocks derived from PLL0 / ACLK outside this
/// crate (LCD SPI0, the scheduler's mtime rate = cpu / 50). UARTHS and SPI1 are re-clocked
/// internally. Returns false when all slots are taken. Registering the same fn twice is a no-op.
pub fn on_cpu_change(f: fn(u32)) -> bool {
    let p = f as usize;
    for h in &HOOKS {
        match h.compare_exchange(0, p, Ordering::AcqRel, Ordering::Acquire) {
            Ok(_) => return true,
            Err(v) if v == p => return true,
            Err(_) => {}
        }
    }
    false
}

/// PLL0 (clkr 0, clkf, clkod) closest to `hz`: VCO = 26 MHz * (clkf + 1) in 350..1750 MHz.
fn pll0_params(hz: u32) -> (u8, u8, u32) {
    let mut best = (0u8, 0u8, 0u32);
    for f in 13u32..64 {
        let vco = IN0_HZ as u64 * (f as u64 + 1);
        if !(350_000_000..=1_750_000_000).contains(&vco) {
            continue;
        }
        for od in 0u32..16 {
            let out = (vco / (od as u64 + 1)) as u32;
            if out.abs_diff(hz) < best.2.abs_diff(hz) {
                best = (f as u8, od as u8, out);
            }
        }
    }
    best
}

/// Set the CPU (= ACLK = PLL0 / 2) as close to `hz` as PLL0 allows (26 MHz steps up to 832 MHz;
/// stock is 390 MHz, the K210 is specified to 400 MHz: above that is overclocking). Runs with this
/// hart's interrupts masked; the other hart keeps running (at 26 MHz during the PLL relock, a few
/// microseconds). Call with SPI / DMA transfers idle. Afterwards UARTHS keeps its baud rate, SPI1
/// its bit rate, and the `on_cpu_change` hooks run on this hart. Returns the new CPU clock.
pub fn set_cpu_hz(hz: u32) -> u32 {
    let (f, od, _) = pll0_params(hz.saturating_mul(2));
    crate::uarths::flush();
    let mie: usize;
    unsafe { core::arch::asm!("csrrci {0}, mstatus, 8", out(reg) mie) };
    let s = sysctl();
    // Run from IN0 while PLL0 relocks. The ACLK mux is glitch-free: it needs edges of the old clock
    // to finish switching, so PLL0 must keep running for a moment (stopping it at once froze ACLK).
    s.clk_sel0().modify(|_, w| w.aclk_sel().clear_bit());
    crate::delay_us(10);
    s.pll0().modify(|_, w| w.out_en().clear_bit().pwrd().clear_bit());
    s.pll0().modify(|_, w| unsafe { w.clkr().bits(0).clkf().bits(f).clkod().bits(od).bwadj().bits(f).bypass().clear_bit() });
    s.pll0().modify(|_, w| w.pwrd().set_bit());
    crate::delay_us(1);
    s.pll0().modify(|_, w| w.reset().clear_bit());
    s.pll0().modify(|_, w| w.reset().set_bit());
    crate::delay_us(1);
    s.pll0().modify(|_, w| w.reset().clear_bit());
    // PLL0 is locked when both lock bits read 1 (SDK sysctl_pll_is_lock; PLL1 / PLL2: bit 0); bit 0
    // alone can show early and switching ACLK onto an unlocked PLL0 hangs the CPU
    while s.pll_lock().read().pll_lock0().bits() & 3 != 3 {
        s.pll_lock().modify(|_, w| w.pll_slip_clear0().set_bit());
    }
    s.pll0().modify(|_, w| w.out_en().set_bit());
    crate::delay_us(10);
    s.clk_sel0().modify(|_, w| unsafe { w.aclk_divider_sel().bits(0).aclk_sel().set_bit() });
    crate::delay_us(10);
    crate::uarths::reclock();
    crate::spi::reclock();
    if mie & 8 != 0 {
        unsafe { core::arch::asm!("csrsi mstatus, 8") };
    }
    let cpu = cpu_hz();
    for h in &HOOKS {
        let p = h.load(Ordering::Acquire);
        if p != 0 {
            let f: fn(u32) = unsafe { core::mem::transmute(p) };
            f(cpu);
        }
    }
    cpu
}
