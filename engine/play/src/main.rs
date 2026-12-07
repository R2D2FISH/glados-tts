//! Plays ttsrun's output on the speaker: /TTS/OUT0.RAW .. OUT9.RAW (mono s16 at 24 kHz), each loaded whole into RAM
//! first so the SD card isn't read during playback, out of I2S1 by DMA in two alternating blocks. The gain is in
//! /TTS/GAIN.TXT as whole dB (e.g. -18), default -24 dB, never above 0; each line fades in and out over 10 ms.
//! A 1 s 440 Hz tone plays first as a format check. Afterwards I2S keeps sending silence, to tell the amp's idle noise apart from undriven inputs.
#![no_std]
#![no_main]

use embedded_sdmmc::{Mode, VolumeIdx};
use k210::{dmac, fpioa, i2s, println, sysctl, Function};
use k210_rt as _;

const RATE: u32 = 24_000;
const BLOCK: usize = 12_000; // frames per DMA block (0.5 s)
const MAX_PCM: usize = 2 << 20; // bytes: 43 s
const FADE: usize = 240;

static mut PCM: [u8; MAX_PCM] = [0; MAX_PCM];
static mut BUF: [[u32; 2 * BLOCK]; 2] = [[0; 2 * BLOCK]; 2];

fn play(pcm: &[i16], gain: f32) {
    let n = pcm.len();
    let mut k = 0;
    let mut first = true;
    let mut i = 0;
    loop {
        let buf = dmac::uncached(unsafe { core::ptr::addr_of_mut!(BUF[k]) } as *mut u32);
        for j in 0..BLOCK {
            let f = i + j;
            let s = if f < n {
                let ramp = (f.min(n - 1 - f).min(FADE) as f32) / FADE as f32;
                (pcm[f] as f32 * gain * ramp) as i16
            } else {
                0
            };
            let v = s as u16 as u32;
            unsafe {
                buf.add(2 * j).write_volatile(v);
                buf.add(2 * j + 1).write_volatile(v);
            }
        }
        if !first {
            dmac::wait(3);
        }
        i2s::tx_dma(i2s::Dev::I2s1, 3, buf, 2 * BLOCK);
        first = false;
        k ^= 1;
        i += BLOCK;
        if i >= n {
            break;
        }
    }
    dmac::wait(3);
}

fn silence(blocks: usize) {
    let s: [i16; 0] = [];
    for _ in 0..blocks {
        play(&s, 0.0);
    }
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    sysctl::pll2_audio();
    fpioa::set_function(dock::pins::SPK_DATA, Function::I2S1_OUT_D1);
    fpioa::set_function(dock::pins::SPK_BCK, Function::I2S1_SCLK);
    fpioa::set_function(dock::pins::SPK_WS, Function::I2S1_WS);
    i2s::init(i2s::Dev::I2s1);
    let rate = i2s::set_rate(i2s::Dev::I2s1, RATE);
    println!("\nplay: I2S1 at {rate} Hz");
    // refuse to drive the amp at a wrong clock: it decodes garbage there (full-scale noise on 2026-10-28)
    if rate.abs_diff(RATE) > RATE / 50 {
        println!("rate off by more than 2%: not playing");
        k210::idle()
    }
    i2s::tx_enable(i2s::Dev::I2s1, 1, i2s::Align::Right);
    silence(2);

    let (vm, _) = match dock::sd() {
        Ok(v) => v,
        Err(e) => {
            println!("SD: {e:?}");
            loop {
                silence(1);
            }
        }
    };
    let vol = vm.open_volume(VolumeIdx(0)).unwrap();
    let root = vol.open_root_dir().unwrap();
    let dir = root.open_dir("TTS").expect("/TTS");
    let mut db: i32 = -24;
    if let Ok(f) = dir.open_file_in_dir("GAIN.TXT", Mode::ReadOnly) {
        let mut b = [0u8; 16];
        let n = f.read(&mut b).unwrap_or(0);
        let (neg, d) = match b[..n].first() {
            Some(b'-') => (true, &b[1..n]),
            _ => (false, &b[..n]),
        };
        let v = d.iter().take_while(|c| c.is_ascii_digit()).fold(0i32, |a, &c| a * 10 + (c - b'0') as i32);
        db = if neg { -v } else { v };
    }
    db = db.min(0);
    let gain = libm::powf(10.0, db as f32 / 20.0);
    println!("gain {db} dB (x{gain:.4})");

    let pcm = unsafe { &mut *core::ptr::addr_of_mut!(PCM) };
    // a known signal first: 1 s of 440 Hz at half scale before the gain (clean tone = the format is right)
    let tone = unsafe { core::slice::from_raw_parts_mut(pcm.as_mut_ptr() as *mut i16, RATE as usize) };
    for (k, v) in tone.iter_mut().enumerate() {
        *v = (16384.0 * libm::sinf(k as f32 * 440.0 * 2.0 * core::f32::consts::PI / RATE as f32)) as i16;
    }
    println!("tone: 1 s 440 Hz");
    play(tone, gain);
    silence(2);
    for i in 0..10u8 {
        let mut nm = *b"OUT0.RAW";
        nm[3] = b'0' + i;
        let nm = core::str::from_utf8(&nm).unwrap();
        let Ok(f) = dir.open_file_in_dir(nm, Mode::ReadOnly) else { continue };
        let mut len = 0;
        while len < MAX_PCM {
            match f.read(&mut pcm[len..]) {
                Ok(0) | Err(_) => break,
                Ok(r) => len += r,
            }
        }
        drop(f);
        let s = unsafe { core::slice::from_raw_parts(pcm.as_ptr() as *const i16, len / 2) };
        let peak = s.iter().map(|v| (*v as i32).abs()).max().unwrap_or(0);
        println!("{nm}: {:.2} s, peak {peak}", s.len() as f32 / RATE as f32);
        play(s, gain);
        silence(2);
    }
    println!("play done; sending silence");
    loop {
        silence(1);
    }
}

#[no_mangle]
fn trap_handler(mcause: usize, mepc: usize, mtval: usize) -> ! {
    println!("TRAP mcause {mcause:#x} mepc {mepc:#x} mtval {mtval:#x}");
    k210::idle()
}

#[panic_handler]
fn panic(info: &core::panic::PanicInfo) -> ! {
    println!("PANIC {info}");
    k210::idle()
}
