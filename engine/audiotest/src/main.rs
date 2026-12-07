//! M3: audio by DMA. 3 s of mic (I2S0 RX, 16 kHz) into RAM -> /OUT/MIC.WAV on the SD card, then 1 s of
//! a 24 kHz-rate 440 Hz tone out of I2S1 (speaker amp). Both transfers are timed against the cycle
//! counter to check the PLL2 / I2S clocking.
#![no_std]
#![no_main]

use embedded_sdmmc::{Mode, VolumeIdx};
use k210::{dmac, fpioa, i2s, println, sysctl, Function};
use k210_rt as _;

const MIC_RATE: u32 = 16_000;
const MIC_SECS: usize = 3;
const MIC_WORDS: usize = MIC_RATE as usize * MIC_SECS * 2;
const SPK_RATE: u32 = 24_000;
const SPK_WORDS: usize = SPK_RATE as usize * 2;

static mut MIC: [u32; MIC_WORDS] = [0; MIC_WORDS];
static mut SPK: [u32; SPK_WORDS] = [0; SPK_WORDS];
static mut PCM: [u8; MIC_WORDS] = [0; MIC_WORDS]; // mono s16 = 2 bytes per frame = MIC_WORDS bytes

fn secs(c0: u64) -> f32 {
    (k210::cycles() - c0) as f32 / sysctl::cpu_hz() as f32
}

fn wav_header(rate: u32, bytes: u32) -> [u8; 44] {
    let mut h = [0u8; 44];
    h[0..4].copy_from_slice(b"RIFF");
    h[4..8].copy_from_slice(&(36 + bytes).to_le_bytes());
    h[8..16].copy_from_slice(b"WAVEfmt ");
    h[16..20].copy_from_slice(&16u32.to_le_bytes());
    h[20..22].copy_from_slice(&1u16.to_le_bytes());
    h[22..24].copy_from_slice(&1u16.to_le_bytes());
    h[24..28].copy_from_slice(&rate.to_le_bytes());
    h[28..32].copy_from_slice(&(rate * 2).to_le_bytes());
    h[32..34].copy_from_slice(&2u16.to_le_bytes());
    h[34..36].copy_from_slice(&16u16.to_le_bytes());
    h[36..40].copy_from_slice(b"data");
    h[40..44].copy_from_slice(&bytes.to_le_bytes());
    h
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    let pll2 = sysctl::pll2_audio();
    println!("\naudiotest: PLL2 {pll2} Hz");

    // --- mic: I2S0 RX ch0, WS 30, BCK 32, DATA 20 ---
    fpioa::set_function(dock::pins::MIC_DATA, Function::I2S0_IN_D0);
    fpioa::set_function(dock::pins::MIC_WS, Function::I2S0_WS);
    fpioa::set_function(dock::pins::MIC_BCK, Function::I2S0_SCLK);
    i2s::init(i2s::Dev::I2s0);
    let rate = i2s::set_rate(i2s::Dev::I2s0, MIC_RATE);
    i2s::rx_enable(i2s::Dev::I2s0, 0);
    k210::delay_us(100_000); // let the mic settle
    let mic = dmac::uncached(core::ptr::addr_of_mut!(MIC) as *mut u32);
    let c0 = k210::cycles();
    i2s::rx_dma(i2s::Dev::I2s0, 1, mic, MIC_WORDS);
    dmac::wait(1);
    let t = secs(c0);
    println!("mic: {MIC_SECS} s at {rate} Hz captured by DMA in {t:.3} s");
    // left channel, 32-bit sign-extended words: take the top 16 bits
    let pcm = unsafe { &mut *core::ptr::addr_of_mut!(PCM) };
    let (mut sum, mut peak) = (0f64, 0i32);
    for i in 0..MIC_WORDS / 2 {
        let v = unsafe { mic.add(2 * i).read_volatile() } as i32;
        let s = (v >> 16) as i16;
        sum += (s as f64) * (s as f64);
        peak = peak.max((s as i32).abs());
        pcm[2 * i..2 * i + 2].copy_from_slice(&s.to_le_bytes());
    }
    let rms = libm_sqrt(sum / (MIC_WORDS / 2) as f64);
    println!("mic level: rms {rms:.0}, peak {peak} (of 32767)");

    match dock::sd() {
        Ok((vm, _)) => {
            let vol = vm.open_volume(VolumeIdx(0)).unwrap();
            let root = vol.open_root_dir().unwrap();
            let out = root.open_dir("OUT").unwrap();
            let f = out.open_file_in_dir("MIC.WAV", Mode::ReadWriteCreateOrTruncate).unwrap();
            f.write(&wav_header(rate, pcm.len() as u32)).unwrap();
            f.write(pcm).unwrap();
            f.close().unwrap();
            println!("saved /OUT/MIC.WAV ({} bytes)", 44 + pcm.len());
        }
        Err(e) => println!("SD: {e:?}"),
    }

    // --- speaker: I2S1 TX ch1, WS 33, DATA 34, BCK 35 ---
    fpioa::set_function(dock::pins::SPK_DATA, Function::I2S1_OUT_D1);
    fpioa::set_function(dock::pins::SPK_BCK, Function::I2S1_SCLK);
    fpioa::set_function(dock::pins::SPK_WS, Function::I2S1_WS);
    i2s::init(i2s::Dev::I2s1);
    let srate = i2s::set_rate(i2s::Dev::I2s1, SPK_RATE);
    i2s::tx_enable(i2s::Dev::I2s1, 1, i2s::Align::Right);
    let spk = dmac::uncached(core::ptr::addr_of_mut!(SPK) as *mut u32);
    // 440 Hz by a phase accumulator + parabolic sine approximation, quiet (-20 dBFS)
    let mut ph = 0f32;
    for i in 0..SPK_WORDS / 2 {
        let x = ph * 2.0 - 1.0; // -1..1
        let s = 4.0 * x * (1.0 - if x < 0.0 { -x } else { x }); // ~sin
        let v = (s * 3277.0) as i16 as u16 as u32;
        unsafe {
            spk.add(2 * i).write_volatile(v);
            spk.add(2 * i + 1).write_volatile(v);
        }
        ph += 440.0 / srate as f32;
        if ph >= 1.0 {
            ph -= 1.0;
        }
    }
    let c0 = k210::cycles();
    i2s::tx_dma(i2s::Dev::I2s1, 3, spk, SPK_WORDS);
    dmac::wait(3);
    println!("speaker: 1 s at {srate} Hz played by DMA in {:.3} s", secs(c0));
    println!("audiotest done");
    k210::idle()
}

fn libm_sqrt(x: f64) -> f64 {
    let r: f64;
    unsafe { core::arch::asm!("fsqrt.d {0}, {1}", out(freg) r, in(freg) x) };
    r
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
