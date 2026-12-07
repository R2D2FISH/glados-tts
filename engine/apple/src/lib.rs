//! The Apple-silicon voice: webtts's engine, the conv chains on Core ML (mlspec + coreml), and a C API (ffi) for the
//! macOS system-voice extension. The `glados` command line (main.rs) uses the same pieces.
#[cfg(target_os = "macos")]
pub mod coreml;
pub mod ffi;
pub mod mlspec;
pub mod voice;
