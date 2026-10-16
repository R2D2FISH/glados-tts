//! High-speed GPIO (32 channels, routed to pads with fpioa::set_function(pin, GPIOHSn)).
use crate::pac;

fn regs() -> &'static pac::gpiohs::RegisterBlock {
    unsafe { &*pac::Gpiohs::ptr() }
}

pub fn set_output(ch: u8) {
    let r = regs();
    r.input_en().modify(|v, w| unsafe { w.bits(v.bits() & !(1 << ch)) });
    r.output_en().modify(|v, w| unsafe { w.bits(v.bits() | (1 << ch)) });
}

pub fn set_input(ch: u8) {
    let r = regs();
    r.output_en().modify(|v, w| unsafe { w.bits(v.bits() & !(1 << ch)) });
    r.input_en().modify(|v, w| unsafe { w.bits(v.bits() | (1 << ch)) });
}

pub fn write(ch: u8, high: bool) {
    regs().output_val().modify(|v, w| unsafe { w.bits(if high { v.bits() | (1 << ch) } else { v.bits() & !(1 << ch) }) });
}

pub fn read(ch: u8) -> bool {
    regs().input_val().read().bits() & (1 << ch) != 0
}
