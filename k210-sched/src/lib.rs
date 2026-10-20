//! Thin async scheduler for the K210's two harts.
//!
//! - One cooperative executor per hart (`exec`): tasks are `async` blocks spawned on the hart that
//!   runs them and never move. A wake from the other hart sets a ready bit and sends an IPI; an idle
//!   hart sleeps in `wfi`.
//! - Cross-hart communication (`sync`): `Channel` (bounded queue, async send/recv), `Signal` (latest
//!   value), `SpinMutex` (short critical sections, interrupts masked while held).
//! - Time (`time`): CLINT `mtime`, per-hart `mtimecmp` interrupts, `sleep_us`, `Ticker`.
//!
//! Typical start-up:
//!
//! ```ignore
//! fn main() -> ! {
//!     k210_sched::time::init(k210::sysctl::cpu_hz() as u64 / 50);
//!     k210_sched::start_hart1(hart1);
//!     k210_sched::spawn(game_loop());
//!     k210_sched::run()
//! }
//! fn hart1() -> ! {
//!     k210_sched::spawn(raster_loop());
//!     k210_sched::run()
//! }
//! ```
//!
//! Memory model: everything shared lives in ordinary (cached) SRAM and is synchronized with atomics,
//! which assumes the two harts' L1 data caches are coherent (checked by the `dualtest` firmware on the
//! board). DMA/KPU buffers keep their own rule: CPU access through the uncached alias only.
#![no_std]

pub mod exec;
pub mod sync;
pub mod time;

pub use exec::{block_on, run, spawn, spawn_named, yield_now};
pub use k210_rt::{hart_id, start_hart1};
