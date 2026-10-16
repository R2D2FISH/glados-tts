//! Per-hart cooperative executor.
//!
//! Each hart owns up to `MAX_TASKS` tasks, stored in that hart's bump arena (`ARENA_BYTES`; tasks are
//! long-lived, finished tasks free their slot but not their bytes). A task's waker is its (hart,
//! slot) id: waking sets the slot's bit in the owner's ready mask and, across harts, sends an IPI.
use core::future::Future;
use core::pin::Pin;
use core::ptr::NonNull;
use core::sync::atomic::{AtomicU32, Ordering};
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

// Touched only by the owning hart (spawn and run never cross harts), so no lock.
static mut LOCAL: [Local; HARTS] = [const { Local { tasks: [None; MAX_TASKS], arena: Arena { buf: [0; ARENA_BYTES], used: 0 } } }; HARTS];

fn local() -> &'static mut Local {
    unsafe { &mut (*core::ptr::addr_of_mut!(LOCAL))[hart_id()] }
}

/// Spawn `fut` on the calling hart; it is first polled by this hart's `run`. Panics when the hart's
/// task slots or arena are full.
pub fn spawn<F: Future<Output = ()> + 'static>(fut: F) {
    let l = local();
    let slot = l.tasks.iter().position(|t| t.is_none()).expect("k210-sched: no free task slot");
    let align = core::mem::align_of::<F>();
    let size = core::mem::size_of::<F>();
    let base = l.arena.buf.as_mut_ptr() as usize;
    let start = (base + l.arena.used + align - 1) & !(align - 1);
    assert!(start + size <= base + ARENA_BYTES, "k210-sched: task arena full");
    l.arena.used = start + size - base;
    let p = start as *mut F;
    unsafe { p.write(fut) };
    l.tasks[slot] = NonNull::new(p as *mut dyn Future<Output = ()>);
    READY[hart_id()].fetch_or(1 << slot, Ordering::Release);
}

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
            if let Poll::Ready(()) = unsafe { Pin::new_unchecked(t.as_mut()) }.poll(&mut cx) {
                unsafe { core::ptr::drop_in_place(t.as_ptr()) };
                l.tasks[slot] = None;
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
