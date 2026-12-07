//! Per-hart cooperative executor.
//!
//! Each hart owns up to `MAX_TASKS` tasks, stored in that hart's bump arena (`ARENA_BYTES`; tasks are
//! long-lived, finished tasks free their slot but not their bytes). A task's waker is its (hart,
//! slot) id: waking sets the slot's bit in the owner's ready mask and, across harts, sends an IPI.
//!
//! Diagnostics (cheap: two `mtime` reads per poll): every task has a name (`spawn_named`, or its
//! future's type name), a poll count, and its longest and total poll time; `current(hart)` names the
//! task a hart is polling right now and for how long, so a watchdog on the other hart can name a task
//! that never awaits; `ready_mask(hart)`; and `set_slow_poll` reports any single poll over a limit.
use core::future::Future;
use core::pin::Pin;
use core::ptr::NonNull;
use core::sync::atomic::{AtomicPtr, AtomicU32, AtomicU64, AtomicUsize, Ordering};
use core::task::{Context, Poll, RawWaker, RawWakerVTable, Waker};

use k210_rt::{hart_id, ipi};

pub const HARTS: usize = 2;
pub const MAX_TASKS: usize = 32;
pub const ARENA_BYTES: usize = 32 * 1024;

static READY: [AtomicU32; HARTS] = [AtomicU32::new(0), AtomicU32::new(0)];

#[repr(C, align(16))]
struct Arena {
    buf: [u8; ARENA_BYTES],
    used: usize,
}

struct Local {
    tasks: [Option<NonNull<dyn Future<Output = ()>>>; MAX_TASKS],
    arena: Arena,
}

/// Per-task counters, written by the owning hart and readable from both.
struct Stat {
    name: AtomicPtr<&'static str>, // into the arena, written once per spawn
    polls: AtomicU32,
    max: AtomicU64,
    busy: AtomicU64,
}

static STATS: [[Stat; MAX_TASKS]; HARTS] = [const {
    [const { Stat { name: AtomicPtr::new(core::ptr::null_mut()), polls: AtomicU32::new(0), max: AtomicU64::new(0), busy: AtomicU64::new(0) } }; MAX_TASKS]
}; HARTS];
/// Per hart: the slot being polled + 1 (0: none) and when that poll started.
static CURRENT: [AtomicU32; HARTS] = [AtomicU32::new(0), AtomicU32::new(0)];
static POLL_START: [AtomicU64; HARTS] = [AtomicU64::new(0), AtomicU64::new(0)];
static SLOW_LIMIT: AtomicU64 = AtomicU64::new(u64::MAX);
static SLOW_HOOK: AtomicUsize = AtomicUsize::new(0);

// Touched only by the owning hart (spawn and run never cross harts), so no lock.
static mut LOCAL: [Local; HARTS] = [const { Local { tasks: [None; MAX_TASKS], arena: Arena { buf: [0; ARENA_BYTES], used: 0 } } }; HARTS];

fn local() -> &'static mut Local {
    unsafe { &mut (*core::ptr::addr_of_mut!(LOCAL))[hart_id()] }
}

/// Spawn `fut` on the calling hart; it is first polled by this hart's `run`. Panics when the hart's
/// task slots or arena are full. The task is named after the future's type (`spawn_named` to choose).
pub fn spawn<F: Future<Output = ()> + 'static>(fut: F) {
    spawn_named(core::any::type_name::<F>(), fut)
}

/// `spawn` with a name for the diagnostics (`tasks`, `current`, the slow-poll hook).
pub fn spawn_named<F: Future<Output = ()> + 'static>(name: &'static str, fut: F) {
    let l = local();
    let slot = l.tasks.iter().position(|t| t.is_none()).expect("k210-sched: no free task slot");
    let name = l.arena.alloc(name);
    let p = l.arena.alloc(fut);
    l.tasks[slot] = NonNull::new(p as *mut dyn Future<Output = ()>);
    let st = &STATS[hart_id()][slot];
    st.polls.store(0, Ordering::Relaxed);
    st.max.store(0, Ordering::Relaxed);
    st.busy.store(0, Ordering::Relaxed);
    st.name.store(name, Ordering::Release);
    LIVE[hart_id()].fetch_or(1 << slot, Ordering::Release);
    READY[hart_id()].fetch_or(1 << slot, Ordering::Release);
}

impl Arena {
    fn alloc<T>(&mut self, v: T) -> *mut T {
        let (align, size) = (core::mem::align_of::<T>(), core::mem::size_of::<T>());
        let base = self.buf.as_mut_ptr() as usize;
        let start = (base + self.used + align - 1) & !(align - 1);
        assert!(start + size <= base + ARENA_BYTES, "k210-sched: task arena full");
        self.used = start + size - base;
        let p = start as *mut T;
        unsafe { p.write(v) };
        p
    }
}

/// A task's diagnostics; times are in `mtime` ticks (`time::ticks_to_us`).
#[derive(Clone, Copy, Debug)]
pub struct TaskInfo {
    pub hart: usize,
    pub slot: usize,
    pub name: &'static str,
    pub polls: u32,
    /// Longest single poll.
    pub max_poll: u64,
    /// All polls together.
    pub busy: u64,
}

fn info(hart: usize, slot: usize) -> TaskInfo {
    let st = &STATS[hart][slot];
    let name = st.name.load(Ordering::Acquire);
    TaskInfo {
        hart,
        slot,
        name: if name.is_null() { "?" } else { unsafe { *name } },
        polls: st.polls.load(Ordering::Relaxed),
        max_poll: st.max.load(Ordering::Relaxed),
        busy: st.busy.load(Ordering::Relaxed),
    }
}

/// Call `f` for each task spawned on `hart` that has not finished (from either hart). Counts read
/// from the other hart may be one poll stale.
pub fn tasks(hart: usize, mut f: impl FnMut(TaskInfo)) {
    let live = LIVE[hart].load(Ordering::Acquire);
    for slot in 0..MAX_TASKS {
        if live & (1 << slot) != 0 {
            f(info(hart, slot));
        }
    }
}

/// The task `hart` is polling right now and for how many ticks so far (None: between polls or
/// asleep). From the other hart this names a task that runs without awaiting.
pub fn current(hart: usize) -> Option<(TaskInfo, u64)> {
    let c = CURRENT[hart].load(Ordering::Acquire);
    let t0 = POLL_START[hart].load(Ordering::Acquire);
    (c != 0).then(|| (info(hart, c as usize - 1), crate::time::now().saturating_sub(t0)))
}

/// `hart`'s ready mask: bit n set = task slot n is waiting to be polled.
pub fn ready_mask(hart: usize) -> u32 {
    READY[hart].load(Ordering::Acquire)
}

/// Call `hook(task, ticks)` after any single poll that ran `limit_us` or longer, on the hart that
/// polled it (e.g. print, or panic as a debug assert). `limit_us` 0 turns it off.
pub fn set_slow_poll(limit_us: u64, hook: fn(&TaskInfo, u64)) {
    SLOW_HOOK.store(hook as usize, Ordering::Release);
    let t = if limit_us == 0 { u64::MAX } else { crate::time::us_to_ticks(limit_us).max(1) };
    SLOW_LIMIT.store(t, Ordering::Release);
}

/// Live task slots per hart (for `tasks` on the other hart).
static LIVE: [AtomicU32; HARTS] = [AtomicU32::new(0), AtomicU32::new(0)];

fn wake_id(id: usize) {
    let (h, slot) = (id >> 8, id & 0xff);
    READY[h].fetch_or(1 << slot, Ordering::Release);
    if h != hart_id() {
        ipi(h);
    }
}

static VTABLE: RawWakerVTable = RawWakerVTable::new(
    |p| RawWaker::new(p, &VTABLE),
    |p| wake_id(p as usize),
    |p| wake_id(p as usize),
    |_| {},
);

fn waker(h: usize, slot: usize) -> Waker {
    unsafe { Waker::from_raw(RawWaker::new(((h << 8) | slot) as *const (), &VTABLE)) }
}

/// Machine interrupts this executor sleeps on: software (IPI), timer, external (PLIC).
fn enable_interrupts() {
    unsafe {
        core::arch::asm!("csrs mie, {0}", in(reg) (1usize << 3) | (1 << 7) | (1 << 11));
        core::arch::asm!("csrs mstatus, {0}", in(reg) 1usize << 3);
    }
}

/// Run this hart's tasks forever, sleeping in `wfi` whenever none is ready.
pub fn run() -> ! {
    let h = hart_id();
    enable_interrupts();
    loop {
        let mask = READY[h].swap(0, Ordering::AcqRel);
        if mask == 0 {
            // check-then-sleep with interrupts masked: a wake that lands in between leaves its
            // interrupt pending, and wfi returns at once for a pending enabled interrupt
            crate::sync::critical(|| {
                if READY[h].load(Ordering::Acquire) == 0 {
                    unsafe { core::arch::asm!("wfi") };
                }
            });
            continue;
        }
        let l = local();
        for slot in 0..MAX_TASKS {
            if mask & (1 << slot) == 0 {
                continue;
            }
            let Some(mut t) = l.tasks[slot] else { continue };
            let w = waker(h, slot);
            let mut cx = Context::from_waker(&w);
            let t0 = crate::time::now();
            POLL_START[h].store(t0, Ordering::Relaxed);
            CURRENT[h].store(slot as u32 + 1, Ordering::Release);
            let done = unsafe { Pin::new_unchecked(t.as_mut()) }.poll(&mut cx).is_ready();
            CURRENT[h].store(0, Ordering::Release);
            let dt = crate::time::now() - t0;
            let st = &STATS[h][slot];
            st.polls.store(st.polls.load(Ordering::Relaxed).wrapping_add(1), Ordering::Relaxed);
            st.busy.store(st.busy.load(Ordering::Relaxed) + dt, Ordering::Relaxed);
            if dt > st.max.load(Ordering::Relaxed) {
                st.max.store(dt, Ordering::Relaxed);
            }
            if dt >= SLOW_LIMIT.load(Ordering::Relaxed) {
                let hook = SLOW_HOOK.load(Ordering::Acquire);
                if hook != 0 {
                    let hook: fn(&TaskInfo, u64) = unsafe { core::mem::transmute(hook) };
                    hook(&info(h, slot), dt);
                }
            }
            if done {
                unsafe { core::ptr::drop_in_place(t.as_ptr()) };
                l.tasks[slot] = None;
                LIVE[h].fetch_and(!(1 << slot), Ordering::Release);
            }
        }
    }
}

/// Run one future to completion on the calling hart without an executor (start-up code, tests).
/// Sleeps in `wfi` between polls; the wake from any hart or interrupt ends the sleep.
pub fn block_on<F: Future>(fut: F) -> F::Output {
    static WOKEN: [AtomicU32; HARTS] = [AtomicU32::new(0), AtomicU32::new(0)];
    static BVT: RawWakerVTable = RawWakerVTable::new(
        |p| RawWaker::new(p, &BVT),
        |p| bwake(p as usize),
        |p| bwake(p as usize),
        |_| {},
    );
    fn bwake(h: usize) {
        WOKEN[h].store(1, Ordering::Release);
        if h != hart_id() {
            ipi(h);
        }
    }
    let h = hart_id();
    enable_interrupts();
    let w = unsafe { Waker::from_raw(RawWaker::new(h as *const (), &BVT)) };
    let mut cx = Context::from_waker(&w);
    let mut fut = core::pin::pin!(fut);
    loop {
        WOKEN[h].store(0, Ordering::Release);
        if let Poll::Ready(v) = fut.as_mut().poll(&mut cx) {
            return v;
        }
        crate::sync::critical(|| {
            if WOKEN[h].load(Ordering::Acquire) == 0 {
                unsafe { core::arch::asm!("wfi") };
            }
        });
    }
}

/// Let the other ready tasks on this hart run once.
pub fn yield_now() -> impl Future<Output = ()> {
    struct Yield(bool);
    impl Future for Yield {
        type Output = ();
        fn poll(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<()> {
            if self.0 {
                return Poll::Ready(());
            }
            self.0 = true;
            cx.waker().wake_by_ref();
            Poll::Pending
        }
    }
    Yield(false)
}
