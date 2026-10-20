//! Fast SD reads beside embedded-sdmmc. Its FAT layer reads one 512-byte block per command
//! (CMD17, ~0.9 MiB/s); here a file's contiguous cluster runs each go out as one CMD18, straight into
//! the caller's buffer. embedded-sdmmc still brings the card up (CRC mode on, CMD59), finds
//! directory entries and does all writes; `FastReader` only reads, between its calls.
use crate::{gpiohs_ch, Sd};
use embedded_sdmmc::{embedded_sdmmc_types::sdcard::CardType, DirEntry, TimeSource, VolumeManager};
use core::sync::atomic::{AtomicU32, Ordering};
use k210::{gpiohs, spi, sysctl};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    /// Card not initialised by embedded-sdmmc yet (call `dock::sd()` and `num_bytes` first).
    NoCard,
    /// R1 response with error bits, or none at all (0xFF).
    Cmd { cmd: u8, r1: u8 },
    /// Data error token instead of 0xFE (or 0xFF on timeout).
    Token(u8),
    /// Data block CRC16 mismatch at this LBA.
    Crc(u32),
    /// Card stayed busy after CMD12.
    Busy,
    /// Partition 0 is not FAT32 with 512-byte sectors.
    NotFat32,
    /// The cluster chain ended or left the volume before the file did.
    Chain(u32),
    /// The on-disk directory entry does not match the `DirEntry` (size differs).
    Entry,
}

const CRC16: [u16; 256] = {
    let mut t = [0u16; 256];
    let mut i = 0;
    while i < 256 {
        let mut c = (i as u16) << 8;
        let mut k = 0;
        while k < 8 {
            c = if c & 0x8000 != 0 { (c << 1) ^ 0x1021 } else { c << 1 };
            k += 1;
        }
        t[i] = c;
        i += 1;
    }
    t
};

fn crc16(data: &[u8]) -> u16 {
    data.iter().fold(0, |c, &b| (c << 8) ^ CRC16[((c >> 8) as u8 ^ b) as usize])
}

fn crc7(bytes: &[u8]) -> u8 {
    let mut crc = 0u8;
    for &b in bytes {
        for i in (0..8).rev() {
            let bit = ((b >> i) ^ (crc >> 6)) & 1;
            crc = (crc << 1) & 0x7f;
            if bit != 0 {
                crc ^= 0x09;
            }
        }
    }
    crc
}

fn cs(low: bool) {
    gpiohs::write(gpiohs_ch::SD_CS, !low);
}

/// Send a command, return R1 (first byte with bit 7 clear within 10 bytes, else 0xFF).
fn command(cmd: u8, arg: u32) -> u8 {
    let mut f = [0x40 | cmd, (arg >> 24) as u8, (arg >> 16) as u8, (arg >> 8) as u8, arg as u8, 0];
    f[5] = crc7(&f[..5]) << 1 | 1;
    spi::write(&f);
    if cmd == 12 {
        spi::byte(0xFF); // stuff byte after CMD12
    }
    for _ in 0..10 {
        let r = spi::byte(0xFF);
        if r & 0x80 == 0 {
            return r;
        }
    }
    0xFF
}

/// Wait up to 100 ms (the SD read timeout) for a byte other than `idle`.
fn wait_not(idle: u8) -> u8 {
    let end = k210::cycles() + sysctl::cpu_hz() as u64 / 10;
    loop {
        let b = spi::byte(0xFF);
        if b != idle || k210::cycles() > end {
            return b;
        }
    }
}

static RETRIES: AtomicU32 = AtomicU32::new(0);
/// Bus setting for fast-path reads (`FastReader::tune`); 0 = whatever SPI1 is set to.
static BUS_HZ: AtomicU32 = AtomicU32::new(0);
static BUS_DELAY: AtomicU32 = AtomicU32::new(0);

/// Block reads retried so far (CRC, token or command errors; each retry resumes at the failed block).
pub fn retries() -> u32 {
    RETRIES.load(Ordering::Relaxed)
}

/// Read `buf.len() / 512` blocks from `lba` (block addressing on SDHC/SDXC, bytes on SD1/SD2):
/// CMD17 for one block, CMD18 + CMD12 for more. Every block's CRC16 is checked; a failed block is
/// read again from there (up to 4 times in a row without progress), so a rare bus error costs one
/// command, not the transfer.
pub fn read_blocks(sdhc: bool, lba: u32, buf: &mut [u8]) -> Result<(), Error> {
    assert!(buf.len() % 512 == 0);
    let (hz, delay) = (BUS_HZ.load(Ordering::Relaxed), BUS_DELAY.load(Ordering::Relaxed) as u8);
    if hz == 0 {
        return read_retry(sdhc, lba, buf);
    }
    let (hz0, delay0) = (spi::requested_hz(), spi::rx_delay());
    spi::set_hz(hz);
    spi::set_rx_delay(delay);
    let r = read_retry(sdhc, lba, buf);
    spi::set_hz(hz0);
    spi::set_rx_delay(delay0);
    r
}

fn read_retry(sdhc: bool, lba: u32, buf: &mut [u8]) -> Result<(), Error> {
    let (mut done, mut fails) = (0usize, 0);
    loop {
        match read_run(sdhc, lba + done as u32, &mut buf[done * 512..]) {
            Ok(()) => return Ok(()),
            Err((good, e)) => {
                RETRIES.fetch_add(1, Ordering::Relaxed);
                fails = if good > 0 { 1 } else { fails + 1 };
                if fails > 4 {
                    return Err(e);
                }
                done += good;
            }
        }
    }
}

/// One CMD17 / CMD18 run; on error returns how many leading blocks arrived intact.
fn read_run(sdhc: bool, lba: u32, buf: &mut [u8]) -> Result<(), (usize, Error)> {
    let n = buf.len() / 512;
    if n == 0 {
        return Ok(());
    }
    let multi = n > 1;
    let cmd = if multi { 18 } else { 17 };
    cs(true);
    spi::byte(0xFF);
    let r1 = command(cmd, if sdhc { lba } else { lba * 512 });
    // block i lands in slot i % 2 (data + CRC in one DMA) while block i - 1 is copied and checked
    let drain = |i: usize, buf: &mut [u8]| -> Result<(), Error> {
        let blk = &mut buf[i * 512..][..512];
        spi::rx_copy(i % 2, 0, blk);
        let mut c = [0u8; 2];
        spi::rx_copy(i % 2, 512, &mut c);
        if u16::from_be_bytes(c) != crc16(blk) { Err(Error::Crc(lba + i as u32)) } else { Ok(()) }
    };
    let (mut good, mut err) = (0usize, None);
    if r1 != 0 {
        err = Some(Error::Cmd { cmd, r1 });
    } else {
        for i in 0..n {
            let t = wait_not(0xFF);
            if t != 0xFE {
                // block i - 1 arrived but was not checked yet
                if i > 0 && drain(i - 1, buf).is_ok() {
                    good = i;
                }
                err = Some(Error::Token(t));
                break;
            }
            spi::rx_begin(i % 2, 514);
            let prev = if i > 0 { drain(i - 1, buf) } else { Ok(()) };
            spi::rx_wait();
            if let Err(e) = prev {
                err = Some(e);
                break;
            }
            good = i;
            if i == n - 1 {
                match drain(i, buf) {
                    Ok(()) => good = n,
                    Err(e) => err = Some(e),
                }
            }
        }
    }
    if multi && r1 == 0 {
        let r1 = command(12, 0);
        if wait_not(0x00) != 0xFF {
            err = err.or(Some(Error::Busy));
        } else if r1 != 0 {
            err = err.or(Some(Error::Cmd { cmd: 12, r1 }));
        }
    }
    cs(false);
    spi::byte(0xFF);
    match err {
        None => Ok(()),
        Some(e) => Err((good, e)),
    }
}

/// CMD6 (SWITCH_FUNC) with `arg`; returns the 64-byte switch status (SD spec 4.3.10).
pub fn cmd6(arg: u32) -> Result<[u8; 64], Error> {
    cs(true);
    spi::byte(0xFF);
    let r1 = command(6, arg);
    let mut res = if r1 != 0 { Err(Error::Cmd { cmd: 6, r1 }) } else { Ok(()) };
    let mut st = [0u8; 64];
    if res.is_ok() {
        let t = wait_not(0xFF);
        if t != 0xFE {
            res = Err(Error::Token(t));
        } else {
            spi::read(&mut st);
            let mut c = [0u8; 2];
            spi::read(&mut c);
            if u16::from_be_bytes(c) != crc16(&st) {
                res = Err(Error::Crc(0));
            }
        }
    }
    cs(false);
    spi::byte(0xFF);
    res.map(|_| st)
}

/// Switch the card to high-speed timing (CMD6 mode 1, function group 1 = 1; SD 1.10+, works in SPI
/// mode): rated to 50 MHz, and valid at any lower clock. Returns false when the card has no
/// high-speed mode. Leaves the SPI rate alone (`FastReader::tune` picks it).
pub fn high_speed() -> Result<bool, Error> {
    let st = cmd6(0x80ff_fff1)?;
    spi::idle_clocks(1); // >= 8 clocks before the new timing is used
    // switch status bits 379:376 (low nibble of byte 16): the group 1 function now selected
    Ok(st[16] & 0x0f == 1)
}

/// FAT32 geometry of partition 0 plus a one-sector FAT cache; reads files by their `DirEntry`.
pub struct FastReader {
    sdhc: bool,
    fat_lba: u32,
    data_lba: u32,
    clusters: u32,
    spc: u32,
    fat_cached: u32,
    fat: [u8; 512],
}

impl FastReader {
    pub fn new<T: TimeSource, const D: usize, const F: usize, const V: usize>(
        vm: &VolumeManager<Sd, T, D, F, V>,
    ) -> Result<Self, Error> {
        let sdhc = match vm.device(|c| c.get_card_type()) {
            Some(CardType::SdhcSdxc) => true,
            Some(_) => false,
            None => return Err(Error::NoCard),
        };
        let mut b = [0u8; 512];
        read_blocks(sdhc, 0, &mut b)?;
        let part = if &b[0x52..0x57] == b"FAT32" { 0 } else { u32::from_le_bytes(b[0x1c6..0x1ca].try_into().unwrap()) };
        read_blocks(sdhc, part, &mut b)?;
        let le16 = |o: usize| u16::from_le_bytes([b[o], b[o + 1]]) as u32;
        let le32 = |o: usize| u32::from_le_bytes(b[o..o + 4].try_into().unwrap());
        let (spc, rsvd, nfats, fatsz) = (b[0x0d] as u32, le16(0x0e), b[0x10] as u32, le32(0x24));
        if le16(0x0b) != 512 || le16(0x16) != 0 || spc == 0 || fatsz == 0 || &b[0x52..0x57] != b"FAT32" {
            return Err(Error::NotFat32);
        }
        let fat_lba = part + rsvd;
        let data_lba = fat_lba + nfats * fatsz;
        let total = if le16(0x13) != 0 { le16(0x13) } else { le32(0x20) };
        let clusters = (total - (data_lba - part)) / spc;
        Ok(Self { sdhc, fat_lba, data_lba, clusters, spc, fat_cached: u32::MAX, fat: [0; 512] })
    }

    /// Find the fastest SPI1 rate <= `max_hz` this card reads cleanly, for fast-path reads only
    /// (embedded-sdmmc keeps the rate it set, 25 MHz). Switches the card to high-speed timing first
    /// when it has it (CMD6, in spec up to 50 MHz); without it, rates above 25 MHz overclock the
    /// card's default-speed interface and stay safe only through the CRC check + retry. At each rate
    /// (fastest first) it reads 128 KiB at RX sample delays 0..=4 against a copy read at <= 25 MHz,
    /// and takes the middle of the passing window. Returns (bit rate, sample delay, high speed).
    /// Run again after `sysctl::set_cpu_hz` (the SPI source clock moves with PLL0).
    pub fn tune(&mut self, max_hz: u32) -> Result<(u32, u8, bool), Error> {
        static mut REF: [u8; 64 * 1024] = [0; 64 * 1024];
        static mut TRY: [u8; 64 * 1024] = [0; 64 * 1024];
        let (rf, tr) = unsafe { (&mut *core::ptr::addr_of_mut!(REF), &mut *core::ptr::addr_of_mut!(TRY)) };
        BUS_HZ.store(0, Ordering::Relaxed);
        let (hz0, delay0) = (spi::requested_hz(), spi::rx_delay());
        let hs = high_speed()?;
        spi::set_hz(hz0.min(25_000_000));
        spi::set_rx_delay(0);
        let lba = self.fat_lba; // the FAT: always there, never all 0xFF
        read_retry(self.sdhc, lba, rf)?;
        let src = spi::source_hz();
        let mut best = None;
        for div in (2u32..=16).step_by(2) {
            let hz = src / div;
            if hz > max_hz || hz > 50_000_000 {
                continue;
            }
            spi::set_hz(hz);
            let mut window = 0u32;
            for d in 0..=4u8 {
                spi::set_rx_delay(d);
                let clean = (0..2).all(|k| {
                    tr.fill(0);
                    read_run(self.sdhc, lba + k * 128, tr).is_ok() && (k == 0 && tr[..] == rf[..] || k == 1)
                });
                if clean {
                    window |= 1 << d;
                }
            }
            if window != 0 {
                let (lo, hi) = (window.trailing_zeros(), 31 - window.leading_zeros());
                // a contiguous window: its middle; otherwise the lowest passing delay
                let d = if window == ((1 << (hi + 1)) - 1) & !((1 << lo) - 1) { (lo + hi) / 2 } else { lo };
                best = Some((spi::set_hz(hz), d as u8));
                break;
            }
        }
        spi::set_hz(hz0);
        spi::set_rx_delay(delay0);
        let (hz, d) = best.unwrap_or((hz0.min(25_000_000), 0));
        BUS_HZ.store(hz, Ordering::Relaxed);
        BUS_DELAY.store(d as u32, Ordering::Relaxed);
        Ok((hz, d, hs))
    }

    pub fn cluster_bytes(&self) -> u32 {
        self.spc * 512
    }

    fn lba(&self, cluster: u32) -> u32 {
        self.data_lba + (cluster - 2) * self.spc
    }

    fn valid(&self, c: u32) -> bool {
        (2..self.clusters + 2).contains(&c)
    }

    fn next(&mut self, c: u32) -> Result<u32, Error> {
        let sector = self.fat_lba + c / 128;
        if sector != self.fat_cached {
            self.fat_cached = u32::MAX;
            read_blocks(self.sdhc, sector, &mut self.fat)?;
            self.fat_cached = sector;
        }
        let o = (c % 128) as usize * 4;
        let n = u32::from_le_bytes(self.fat[o..o + 4].try_into().unwrap()) & 0x0fff_ffff;
        if self.valid(n) { Ok(n) } else { Err(Error::Chain(c)) }
    }

    /// `DirEntry::cluster` keeps its number private, so read it from the 32-byte entry on disk.
    fn first_cluster(&mut self, entry: &DirEntry) -> Result<u32, Error> {
        let mut b = [0u8; 512];
        read_blocks(self.sdhc, entry.entry_block.0, &mut b)?;
        let e = &b[entry.entry_offset as usize..][..32];
        if u32::from_le_bytes(e[0x1c..0x20].try_into().unwrap()) != entry.size {
            return Err(Error::Entry);
        }
        Ok((u16::from_le_bytes([e[0x14], e[0x15]]) as u32) << 16 | u16::from_le_bytes([e[0x1a], e[0x1b]]) as u32)
    }

    /// Read from byte `offset` of the file into `buf`; returns the bytes read (short at end of file).
    /// Whole blocks of each contiguous cluster run go out as one CMD18 into `buf` directly; only an
    /// unaligned head or tail block passes through a 512-byte scratch buffer.
    pub fn read(&mut self, entry: &DirEntry, offset: u32, buf: &mut [u8]) -> Result<usize, Error> {
        let end = entry.size.min(offset.saturating_add(buf.len() as u32));
        if offset >= end {
            return Ok(0);
        }
        let cb = self.cluster_bytes();
        let (mut cl, mut cl_pos) = (self.first_cluster(entry)?, 0u32);
        if !self.valid(cl) {
            return Err(Error::Chain(cl));
        }
        while cl_pos + cb <= offset {
            cl = self.next(cl)?;
            cl_pos += cb;
        }
        let (mut pos, mut out) = (offset, 0usize);
        let mut scratch = [0u8; 512];
        while pos < end {
            let (mut last, mut n) = (cl, 1u32);
            while cl_pos + n * cb < end {
                let nx = self.next(last)?;
                if nx != last + 1 {
                    break;
                }
                (last, n) = (nx, n + 1);
            }
            let run_end = end.min(cl_pos + n * cb);
            let mut lba = self.lba(cl) + (pos - cl_pos) / 512;
            let head = (pos % 512) as usize;
            if head != 0 || run_end - pos < 512 {
                read_blocks(self.sdhc, lba, &mut scratch)?;
                let k = (512 - head).min((run_end - pos) as usize);
                buf[out..out + k].copy_from_slice(&scratch[head..head + k]);
                (pos, out, lba) = (pos + k as u32, out + k, lba + 1);
            }
            let whole = ((run_end - pos) / 512) as usize * 512;
            if whole > 0 {
                read_blocks(self.sdhc, lba, &mut buf[out..out + whole])?;
                (pos, out, lba) = (pos + whole as u32, out + whole, lba + (whole / 512) as u32);
            }
            if pos < run_end {
                read_blocks(self.sdhc, lba, &mut scratch)?;
                let k = (run_end - pos) as usize;
                buf[out..out + k].copy_from_slice(&scratch[..k]);
                (pos, out) = (pos + k as u32, out + k);
            }
            if pos < end {
                cl = self.next(last)?;
                cl_pos += n * cb;
            }
        }
        Ok(out)
    }
}
