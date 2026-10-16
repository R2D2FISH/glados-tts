//! Field-programmable IO array: route any of 256 functions to any of the 48 pads.
use crate::fpioa_table::{Function, CONFIG, TIE_EN, TIE_VAL};
use crate::pac;

const NUM_IO: usize = 48;

fn regs() -> &'static pac::fpioa::RegisterBlock {
    unsafe { &*pac::Fpioa::ptr() }
}

/// Apply the SDK's tie table (fixed input values for unrouted functions). Call once at start.
pub fn init() {
    let r = regs();
    for i in 0..8 {
        r.tie_en(i).write(|w| unsafe { w.bits(TIE_EN[i]) });
        r.tie_val(i).write(|w| unsafe { w.bits(TIE_VAL[i]) });
    }
}

/// Route `f` to pad `pin` with the default config, unrouting it from any other pad first.
pub fn set_function(pin: usize, f: Function) {
    assert!(pin < NUM_IO);
    let r = regs();
    let fid = f as usize;
    if fid != Function::RESV0 as usize {
        for i in 0..NUM_IO {
            if i != pin && (r.io(i).read().bits() & 0xff) as usize == fid {
                r.io(i).write(|w| unsafe { w.bits(CONFIG[Function::RESV0 as usize]) });
            }
        }
    }
    r.io(pin).write(|w| unsafe { w.bits(CONFIG[fid]) });
}

/// Set the pull resistor on a pad: 0 none, 1 down, 2 up.
pub fn set_pull(pin: usize, pull: u8) {
    regs().io(pin).modify(|r, w| unsafe { w.bits((r.bits() & !(3 << 16)) | match pull { 1 => 1 << 17, 2 => 1 << 16, _ => 0 }) });
}
