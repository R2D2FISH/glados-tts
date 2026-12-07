//! M4 file service: the SD card over k210-link. Paths are '/'-separated 8.3 names (FAT short names).
//!
//! 0x10 LIST   payload path            -> "NAME.EXT\tsize\td|f\n"...
//! 0x11 CREATE payload path            -> opens (truncates) the write file
//! 0x12 APPEND payload data            -> value = bytes written so far
//! 0x13 CLOSE                          -> value = final size
//! 0x14 READ   addr offset, payload [u32 max][path] -> data (value = file size)
//! 0x15 STAT   payload path            -> value = size (status NOT_FOUND if absent)
//! 0x16 HASH   payload path            -> 32-byte SHA-256 (K210 accelerator), value = size
//! 0x17 MKDIR  payload path            (ok if it exists)
//! 0x18 DELETE payload path
//! 0x19 INFO                           -> value = card size in MiB
#![no_std]
#![no_main]

use core::fmt::Write;
use core::ops::ControlFlow;
use dock::Volumes;
use embedded_sdmmc::{Mode, RawDirectory, RawFile, RawVolume, VolumeIdx};
use k210::{println, sha256::Sha256};
use k210_link::{Handler, Reply, Request};
use k210_rt as _;

const NOT_FOUND: u8 = 4;
const FS_ERROR: u8 = 5;

static mut INBUF: [u8; 65536] = [0; 65536];
static mut OUTBUF: [u8; 65536] = [0; 65536];

struct Fs {
    vm: Volumes,
    vol: RawVolume,
    card_mib: u32,
    wfile: Option<(RawFile, RawDirectory)>,
    written: u32,
}

/// Writes formatted text into a byte buffer.
struct Cursor<'a> {
    buf: &'a mut [u8],
    pos: usize,
}

impl Write for Cursor<'_> {
    fn write_str(&mut self, s: &str) -> core::fmt::Result {
        let n = s.len().min(self.buf.len() - self.pos);
        self.buf[self.pos..self.pos + n].copy_from_slice(&s.as_bytes()[..n]);
        self.pos += n;
        Ok(())
    }
}

fn err(out: &mut [u8], status: u8, e: impl core::fmt::Debug) -> Reply {
    let mut c = Cursor { buf: out, pos: 0 };
    let _ = write!(c, "{e:?}");
    Reply { status, value: 0, len: c.pos }
}

fn text(p: &[u8]) -> &str {
    core::str::from_utf8(p).unwrap_or("")
}

fn not_found(e: &embedded_sdmmc::Error<embedded_sdmmc::SdCardError>) -> bool {
    matches!(e, embedded_sdmmc::Error::NotFound)
}

impl Fs {
    /// Open the directory holding `path`'s last component; returns (dir, name). Caller closes dir.
    fn parent<'p>(&self, path: &'p str) -> Result<(RawDirectory, &'p str), embedded_sdmmc::Error<embedded_sdmmc::SdCardError>> {
        let path = path.trim_matches('/');
        let (dirs, name) = match path.rfind('/') {
            Some(i) => (&path[..i], &path[i + 1..]),
            None => ("", path),
        };
        let mut dir = self.vm.open_root_dir(self.vol)?;
        for part in dirs.split('/').filter(|p| !p.is_empty()) {
            let next = self.vm.open_dir(dir, part);
            self.vm.close_dir(dir)?;
            dir = next?;
        }
        Ok((dir, name))
    }

    fn open_dir(&self, path: &str) -> Result<RawDirectory, embedded_sdmmc::Error<embedded_sdmmc::SdCardError>> {
        let (parent, name) = self.parent(path)?;
        if name.is_empty() {
            return Ok(parent);
        }
        let d = self.vm.open_dir(parent, name);
        self.vm.close_dir(parent)?;
        d
    }

    fn close_write(&mut self) -> Result<u32, embedded_sdmmc::Error<embedded_sdmmc::SdCardError>> {
        if let Some((f, d)) = self.wfile.take() {
            self.vm.close_file(f)?;
            self.vm.close_dir(d)?;
        }
        Ok(self.written)
    }

    fn with_file<T>(&self, path: &str, f: impl FnOnce(&Volumes, RawFile) -> Result<T, embedded_sdmmc::Error<embedded_sdmmc::SdCardError>>) -> Result<T, embedded_sdmmc::Error<embedded_sdmmc::SdCardError>> {
        let (dir, name) = self.parent(path)?;
        let file = match self.vm.open_file_in_dir(dir, name, Mode::ReadOnly) {
            Ok(file) => file,
            Err(e) => {
                let _ = self.vm.close_dir(dir);
                return Err(e);
            }
        };
        let r = f(&self.vm, file);
        self.vm.close_file(file)?;
        self.vm.close_dir(dir)?;
        r
    }
}

impl Handler for Fs {
    fn handle(&mut self, req: &Request, payload: &[u8], out: &mut [u8]) -> Reply {
        let res = match req.cmd {
            0x10 => {
                let dir = match self.open_dir(text(payload)) {
                    Ok(d) => d,
                    Err(e) => return err(out, if not_found(&e) { NOT_FOUND } else { FS_ERROR }, e),
                };
                let mut c = Cursor { buf: out, pos: 0 };
                let r = self.vm.iterate_dir(dir, |e| {
                    let _ = write!(c, "{}\t{}\t{}\n", e.name, e.size, if e.attributes.is_directory() { 'd' } else { 'f' });
                    ControlFlow::Continue(())
                });
                let n = c.pos;
                let _ = self.vm.close_dir(dir);
                r.map(|_| Reply::ok(0, n))
            }
            0x11 => {
                let _ = self.close_write();
                self.written = 0;
                self.parent(text(payload)).and_then(|(dir, name)| match self.vm.open_file_in_dir(dir, name, Mode::ReadWriteCreateOrTruncate) {
                    Ok(f) => {
                        self.wfile = Some((f, dir));
                        Ok(Reply::ok(0, 0))
                    }
                    Err(e) => {
                        let _ = self.vm.close_dir(dir);
                        Err(e)
                    }
                })
            }
            0x12 => match self.wfile {
                Some((f, _)) => self.vm.write(f, payload).map(|_| {
                    self.written += payload.len() as u32;
                    Reply::ok(self.written, 0)
                }),
                None => return err(out, FS_ERROR, "no open file"),
            },
            0x13 => self.close_write().map(|n| Reply::ok(n, 0)),
            0x14 if payload.len() >= 4 => {
                let max = u32::from_le_bytes(payload[..4].try_into().unwrap()) as usize;
                let (offset, path) = (req.addr, text(&payload[4..]));
                let cap = out.len().min(max);
                self.with_file(path, |vm, f| {
                    let size = vm.file_length(f)?;
                    let mut n = 0;
                    if offset < size {
                        vm.file_seek_from_start(f, offset)?;
                        while n < cap && !vm.file_eof(f)? {
                            n += vm.read(f, &mut out[n..cap])?;
                        }
                    }
                    Ok(Reply::ok(size, n))
                })
            }
            0x15 => self.with_file(text(payload), |vm, f| Ok(Reply::ok(vm.file_length(f)?, 0))),
            0x16 => {
                let mut digest = [0u8; 32];
                let r = self.with_file(text(payload), |vm, f| {
                    let size = vm.file_length(f)?;
                    let mut h = Sha256::new(size as usize);
                    let mut buf = [0u8; 4096];
                    while !vm.file_eof(f)? {
                        let n = vm.read(f, &mut buf)?;
                        h.update(&buf[..n]);
                    }
                    digest = h.finish();
                    Ok(Reply::ok(size, 32))
                });
                out[..32].copy_from_slice(&digest);
                r
            }
            0x17 => self.parent(text(payload)).and_then(|(dir, name)| {
                let r = match self.vm.make_dir_in_dir(dir, name) {
                    Ok(()) | Err(embedded_sdmmc::Error::DirAlreadyExists) => Ok(Reply::ok(0, 0)),
                    Err(e) => Err(e),
                };
                let _ = self.vm.close_dir(dir);
                r
            }),
            0x18 => self.parent(text(payload)).and_then(|(dir, name)| {
                let r = self.vm.delete_entry_in_dir(dir, name).map(|_| Reply::ok(0, 0));
                let _ = self.vm.close_dir(dir);
                r
            }),
            0x19 => Ok(Reply::ok(self.card_mib, 0)),
            c => return Reply { status: k210_link::BAD_CMD, value: c as u32, len: 0 },
        };
        match res {
            Ok(r) => r,
            Err(e) => err(out, if not_found(&e) { NOT_FOUND } else { FS_ERROR }, e),
        }
    }
}

#[no_mangle]
fn main() -> ! {
    dock::console(115_200);
    k210_link::crc_init();
    let (vm, bytes) = match dock::sd() {
        Ok(v) => v,
        Err(e) => {
            println!("fsd: SD init failed: {e:?}");
            k210::idle()
        }
    };
    let vol = match vm.open_raw_volume(VolumeIdx(0)) {
        Ok(v) => v,
        Err(e) => {
            println!("fsd: no FAT volume: {e:?}");
            k210::idle()
        }
    };
    println!("fsd ready: card {} MiB", bytes >> 20);
    let mut fs = Fs { vm, vol, card_mib: (bytes >> 20) as u32, wfile: None, written: 0 };
    let (inbuf, outbuf) = unsafe { (&mut *core::ptr::addr_of_mut!(INBUF), &mut *core::ptr::addr_of_mut!(OUTBUF)) };
    k210_link::serve(inbuf, outbuf, &mut fs)
}

#[no_mangle]
fn trap_handler(mcause: usize, mepc: usize, mtval: usize) -> ! {
    println!("fsd TRAP mcause {mcause:#x} mepc {mepc:#x} mtval {mtval:#x}");
    k210::idle()
}

#[panic_handler]
fn panic(info: &core::panic::PanicInfo) -> ! {
    println!("fsd PANIC {info}");
    k210::idle()
}
