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

type Timers = SpinMutex<[Option<(u64, Waker)>; SLOTS]>;
static TIMERS: [Timers; 2] = [const { SpinMutex::new([const { None }; SLOTS]) }; 2];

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

fn rearm(h: usize, timers: &[Option<(u64, Waker)>; SLOTS]) {
    set_cmp(h, timers.iter().flatten().map(|t| t.0).min().unwrap_or(u64::MAX));
}

fn on_timer() {
    let h = hart_id();
    let now = now();
    let mut due: [Option<Waker>; SLOTS] = [const { None }; SLOTS];
    TIMERS[h].lock(|ts| {
        for (i, t) in ts.iter_mut().enumerate() {
            if matches!(t, Some((d, _)) if *d <= now) {
                due[i] = t.take().map(|t| t.1);
            }
        }
        rearm(h, ts);
    });
    for w in due.into_iter().flatten() {
        w.wake();
    }
}

/// Completes once `mtime` reaches `deadline`. Uses one of the polling hart's timer slots while
/// pending (`SLOTS` per hart).
pub struct Timer {
    deadline: u64,
    slot: Option<(usize, usize)>, // (hart, slot)
}

impl Timer {
    pub fn at(deadline: u64) -> Self {
        Self { deadline, slot: None }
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
            if let Some((h, i)) = self.slot.take() {
                TIMERS[h].lock(|ts| ts[i] = None);
            }
            return Poll::Ready(());
        }
        let h = hart_id();
        let (deadline, prev) = (self.deadline, self.slot);
        let slot = TIMERS[h].lock(|ts| {
            let i = match prev {
                Some((ph, pi)) if ph == h => pi,
                _ => ts.iter().position(|t| t.is_none()).expect("k210-sched: no free timer slot"),
            };
            ts[i] = Some((deadline, cx.waker().clone()));
            rearm(h, ts);
            i
        });
        self.slot = Some((h, slot));
        Poll::Pending
    }
}

impl Drop for Timer {
    fn drop(&mut self) {
        if let Some((h, i)) = self.slot.take() {
            TIMERS[h].lock(|ts| ts[i] = None);
        }
    }
}

/// Fixed-rate ticks (e.g. a 30 Hz game frame): `next().await` completes at start + k * period, so
/// the rate does not drift with the work done between ticks. A late tick completes at once; ticks
/// missed by more than one period are skipped (counted in `missed`).
pub struct Ticker {
    next: u64,
    period: u64,
    pub missed: u64,
}

impl Ticker {
    pub fn every_us(us: u64) -> Self {
        let period = us_to_ticks(us);
        Self { next: now() + period, period, missed: 0 }
    }

    pub fn next(&mut self) -> Timer {
        let t = Timer::at(self.next);
        let now = now();
        self.next += self.period;
        if now > self.next {
            let behind = (now - self.next) / self.period + 1;
            self.missed += behind;
            self.next += behind * self.period;
        }
        t
    }
}
