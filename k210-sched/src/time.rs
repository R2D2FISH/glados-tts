//! CLINT time: `mtime` (shared), per-hart `mtimecmp` interrupts driving async sleeps.
//!
//! On the K210 `mtime` counts at the CPU clock / 50 (pass that to `init`); QEMU virt counts at 10 MHz.
use core::future::Future;
use core::pin::Pin;
use core::sync::atomic::{AtomicU64, Ordering};
use core::task::{Context, Poll, Waker};

use crate::sync::SpinMutex;
use k210_rt::hart_id;

const MTIME: usize = 0x0200_BFF8;
const MTIMECMP: usize = 0x0200_4000;
const SLOTS: usize = 16;

static TICKS_PER_SEC: AtomicU64 = AtomicU64::new(10_000_000);

/// A timer slot: the pending deadline and waker, and a generation that changes whenever the slot is
/// freed, so a `Timer` whose slot was freed under it (fired, then taken by another Timer before the
/// first one was polled) can tell the slot is no longer its own.
struct Slot {
    gen: u32,
    pending: Option<(u64, Waker)>,
}

impl Slot {
    fn free(&mut self) -> Option<Waker> {
        self.gen = self.gen.wrapping_add(1);
        self.pending.take().map(|p| p.1)
    }
}

type Timers = SpinMutex<[Slot; SLOTS]>;
static TIMERS: [Timers; 2] = [const { SpinMutex::new([const { Slot { gen: 0, pending: None } }; SLOTS]) }; 2];

/// Set the `mtime` rate and install the timer interrupt hook (call once, on hart 0).
pub fn init(ticks_per_sec: u64) {
    TICKS_PER_SEC.store(ticks_per_sec, Ordering::SeqCst);
    k210_rt::set_timer_hook(on_timer);
    for h in 0..2 {
        set_cmp(h, u64::MAX);
    }
}

/// Change the `mtime` rate after a CPU clock change, e.g.
/// `k210::sysctl::on_cpu_change(|hz| time::set_rate(hz as u64 / 50))`. Timers already pending keep
/// their tick deadlines (they fire early or late by the clock ratio, once); re-create Tickers.
pub fn set_rate(ticks_per_sec: u64) {
    TICKS_PER_SEC.store(ticks_per_sec, Ordering::SeqCst);
}

pub fn ticks_per_sec() -> u64 {
    TICKS_PER_SEC.load(Ordering::Relaxed)
}

/// `mtime` now.
pub fn now() -> u64 {
    unsafe { core::ptr::read_volatile(MTIME as *const u64) }
}

pub fn us_to_ticks(us: u64) -> u64 {
    us * ticks_per_sec() / 1_000_000
}

pub fn ticks_to_us(t: u64) -> u64 {
    t * 1_000_000 / ticks_per_sec()
}

fn set_cmp(h: usize, t: u64) {
    unsafe { core::ptr::write_volatile((MTIMECMP + 8 * h) as *mut u64, t) };
}

fn rearm(h: usize, timers: &[Slot; SLOTS]) {
    set_cmp(h, timers.iter().filter_map(|s| s.pending.as_ref()).map(|p| p.0).min().unwrap_or(u64::MAX));
}

fn on_timer() {
    let h = hart_id();
    let now = now();
    let mut due: [Option<Waker>; SLOTS] = [const { None }; SLOTS];
    TIMERS[h].lock(|ts| {
        for (i, s) in ts.iter_mut().enumerate() {
            if matches!(s.pending, Some((d, _)) if d <= now) {
                due[i] = s.free();
            }
        }
        rearm(h, ts);
    });
    for w in due.into_iter().flatten() {
        w.wake();
    }
}

/// Completes once `mtime` reaches `deadline`. Uses one of the polling hart's timer slots while
/// pending (`SLOTS` per hart). Any number of Timers may be pending on a hart at once.
pub struct Timer {
    deadline: u64,
    slot: Option<(usize, usize, u32)>, // (hart, slot, generation)
}

impl Timer {
    pub fn at(deadline: u64) -> Self {
        Self { deadline, slot: None }
    }

    /// Give up our slot if it is still ours.
    fn release(&mut self) {
        if let Some((h, i, gen)) = self.slot.take() {
            TIMERS[h].lock(|ts| {
                if ts[i].gen == gen {
                    ts[i].free();
                    rearm(h, ts);
                }
            });
        }
    }
}

/// Sleep for `us` microseconds.
pub fn sleep_us(us: u64) -> Timer {
    Timer::at(now() + us_to_ticks(us))
}

impl Future for Timer {
    type Output = ();
    fn poll(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<()> {
        if now() >= self.deadline {
            self.release();
            return Poll::Ready(());
        }
        let h = hart_id();
        if matches!(self.slot, Some((ph, ..)) if ph != h) {
            self.release(); // polled from the other hart now
        }
        let (deadline, prev) = (self.deadline, self.slot);
        let slot = TIMERS[h].lock(|ts| {
            let i = match prev {
                Some((_, pi, gen)) if ts[pi].gen == gen => pi,
                _ => ts.iter().position(|s| s.pending.is_none()).expect("k210-sched: no free timer slot"),
            };
            ts[i].pending = Some((deadline, cx.waker().clone()));
            rearm(h, ts);
            (i, ts[i].gen)
        });
        self.slot = Some((h, slot.0, slot.1));
        Poll::Pending
    }
}

impl Drop for Timer {
    fn drop(&mut self) {
        self.release();
    }
}

/// Fixed-rate ticks (e.g. a 30 Hz game frame): `next().await` completes at start + k * period, so
/// the rate does not drift with the work done between ticks. A late tick completes at once. By
/// default ticks missed beyond that are skipped (counted in `missed`); with `catch_up(n)` up to `n`
/// of them are kept and also complete at once, back to back, so a consumer that needs several ticks
/// per unit of work (two retraces per frame) loses no period when one unit overruns.
pub struct Ticker {
    next: u64,
    period: u64,
    catch_up: u64,
    pub missed: u64,
}

impl Ticker {
    pub fn every_us(us: u64) -> Self {
        let period = us_to_ticks(us);
        Self { next: now() + period, period, catch_up: 0, missed: 0 }
    }

    /// Keep up to `n` missed ticks besides the late one (the backlog never grows past `n`).
    pub fn catch_up(mut self, n: u64) -> Self {
        self.catch_up = n;
        self
    }

    /// Ticks already due besides the next one (`next()` hands out at most `catch_up` of them at once).
    pub fn behind(&self) -> u64 {
        let now = now();
        if now >= self.next + self.period { (now - self.next) / self.period } else { 0 }
    }

    pub fn next(&mut self) -> Timer {
        let t = Timer::at(self.next);
        let now = now();
        self.next += self.period;
        if now > self.next {
            let behind = (now - self.next) / self.period + 1;
            let skip = behind.saturating_sub(self.catch_up);
            self.missed += skip;
            self.next += skip * self.period;
        }
        t
    }
}
