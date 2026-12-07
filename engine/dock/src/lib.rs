//! Maix Dock board support: pin map and bring-up of the console and SD card.
#![no_std]

use embedded_sdmmc::{SdCard, TimeSource, Timestamp, VolumeManager};
use k210::{fpioa, gpiohs, spi, uarths, Function};

pub mod lcd;
pub mod sd;

pub mod pins {
    pub const UART_RX: usize = 4;
    pub const UART_TX: usize = 5;
    pub const LED_B: usize = 12;
    pub const LED_G: usize = 13;
    pub const LED_R: usize = 14;
    pub const BOOT_KEY: usize = 16;
    pub const MIC_DATA: usize = 20;
    pub const SD_MISO: usize = 26;
    pub const SD_CLK: usize = 27;
    pub const SD_MOSI: usize = 28;
    pub const SD_CS: usize = 29;
    pub const MIC_WS: usize = 30;
    pub const MIC_BCK: usize = 32;
    pub const SPK_WS: usize = 33;
    pub const SPK_DATA: usize = 34;
    pub const SPK_BCK: usize = 35;
    // ESP8285 WiFi on 6 (TX) / 7 (RX) / 8 (EN): antenna not fitted, do not enable.
}

/// GPIOHS channels used by the board code.
pub mod gpiohs_ch {
    pub const SD_CS: u8 = 7;
}

pub fn console(baud: u32) {
    fpioa::init();
    k210::dmac::init();
    fpioa::set_function(pins::UART_RX, Function::UARTHS_RX);
    fpioa::set_function(pins::UART_TX, Function::UARTHS_TX);
    uarths::init(baud);
}

pub struct FixedTime;

impl TimeSource for FixedTime {
    fn get_timestamp(&self) -> Timestamp {
        Timestamp::from_calendar(2026, 10, 16, 0, 0, 0).unwrap()
    }
}

pub type Sd = SdCard<spi::Spi1Device, spi::Delay>;
pub type Volumes = VolumeManager<Sd, FixedTime, 6, 4, 1>;

/// Bring up SPI1 + the card (400 kHz init, then 25 MHz). Returns the volume manager and card bytes.
pub fn sd() -> Result<(Volumes, u64), embedded_sdmmc::SdCardError> {
    fpioa::set_function(pins::SD_CLK, Function::SPI1_SCLK);
    fpioa::set_function(pins::SD_MOSI, Function::SPI1_D0);
    fpioa::set_function(pins::SD_MISO, Function::SPI1_D1);
    fpioa::set_function(pins::SD_CS, Function::GPIOHS7);
    spi::init(400_000);
    let dev = spi::Spi1Device::new(gpiohs_ch::SD_CS);
    gpiohs::write(gpiohs_ch::SD_CS, true);
    spi::idle_clocks(10);
    let card = SdCard::new(dev, spi::Delay);
    let bytes = card.num_bytes()?;
    spi::set_hz(25_000_000);
    Ok((VolumeManager::new_with_limits(card, FixedTime, 0), bytes))
}
