//! Cross-hart synchronization: interrupt-masked spin locks, a bounded async channel and a signal.
use core::cell::UnsafeCell;
use core::future::Future;
use core::mem::MaybeUninit;
use core::pin::Pin;
use core::sync::atomic::{AtomicBool, Ordering};
use core::task::{Context, Poll, Waker};

/// Run `f` with this hart's machine interrupts masked (restored after).
#[inline]
pub fn critical<R>(f: impl FnOnce() -> R) -> R {
    let m: usize;
    unsafe { core::arch::asm!("csrrc {0}, mstatus, {1}", out(reg) m, in(reg) 1usize << 3) };
    let r = f();
    if m & (1 << 3) != 0 {
        unsafe { core::arch::asm!("csrs mstatus, {0}", in(reg) 1usize << 3) };
    }
    r
}

/// A spin lock usable from both harts and from interrupt handlers: the holder runs with interrupts
/// masked, so keep the closure short (no awaiting inside: it is a closure, not a guard).
pub struct SpinMutex<T> {
    locked: AtomicBool,
    value: UnsafeCell<T>,
}

unsafe impl<T: Send> Sync for SpinMutex<T> {}
unsafe impl<T: Send> Send for SpinMutex<T> {}

impl<T> SpinMutex<T> {
    pub const fn new(value: T) -> Self {
        Self { locked: AtomicBool::new(false), value: UnsafeCell::new(value) }
    }

    pub fn lock<R>(&self, f: impl FnOnce(&mut T) -> R) -> R {
        critical(|| {
            while self.locked.compare_exchange_weak(false, true, Ordering::Acquire, Ordering::Relaxed).is_err() {
                core::hint::spin_loop();
            }
            let r = f(unsafe { &mut *self.value.get() });
            self.locked.store(false, Ordering::Release);
            r
        })
    }
}

fn wake(w: Option<Waker>) {
    if let Some(w) = w {
        w.wake();
    }
}

struct Ring<T, const N: usize> {
    buf: [MaybeUninit<T>; N],
    head: usize,
    len: usize,
    rx: Option<Waker>,
    tx: Option<Waker>,
}

/// Bounded queue of `N` items between tasks on either hart (or from an interrupt handler with the
/// `try_` calls). Any number of senders and receivers may use it, but only one task waits on each
/// side at a time (the last to wait gets the wake): the usual producer -> consumer pipeline.
pub struct Channel<T, const N: usize> {
    ring: SpinMutex<Ring<T, N>>,
}

impl<T, const N: usize> Default for Channel<T, N> {
    fn default() -> Self {
        Self::new()
    }
}

impl<T, const N: usize> Channel<T, N> {
    pub const fn new() -> Self {
        Self { ring: SpinMutex::new(Ring { buf: [const { MaybeUninit::uninit() }; N], head: 0, len: 0, rx: None, tx: None }) }
    }

    pub fn try_send(&self, v: T) -> Result<(), T> {
        let (r, w) = self.ring.lock(|r| {
            if r.len == N {
                return (Err(v), None);
            }
            let i = (r.head + r.len) % N;
            r.buf[i].write(v);
            r.len += 1;
            (Ok(()), r.rx.take())
        });
        wake(w);
        r
    }

    pub fn try_recv(&self) -> Option<T> {
        let (v, w) = self.ring.lock(|r| {
            if r.len == 0 {
                return (None, None);
            }
            let v = unsafe { r.buf[r.head].assume_init_read() };
            r.head = (r.head + 1) % N;
            r.len -= 1;
            (Some(v), r.tx.take())
        });
        wake(w);
        v
    }

    /// Wait for room, then queue `v`.
    pub fn send(&self, v: T) -> SendFuture<'_, T, N> {
        SendFuture { ch: self, v: Some(v) }
    }

    /// Wait for an item.
    pub fn recv(&self) -> RecvFuture<'_, T, N> {
        RecvFuture { ch: self }
    }

    pub fn len(&self) -> usize {
        self.ring.lock(|r| r.len)
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

impl<T, const N: usize> Drop for Channel<T, N> {
    fn drop(&mut self) {
        while self.try_recv().is_some() {}
    }
}

pub struct SendFuture<'a, T, const N: usize> {
    ch: &'a Channel<T, N>,
    v: Option<T>,
}

impl<T, const N: usize> Unpin for SendFuture<'_, T, N> {}

impl<T, const N: usize> Future for SendFuture<'_, T, N> {
    type Output = ();
    fn poll(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<()> {
        let this = self.get_mut();
        let v = this.v.take().expect("SendFuture polled after completion");
        let (res, w) = this.ch.ring.lock(|r| {
            if r.len == N {
                r.tx = Some(cx.waker().clone());
                return (Err(v), None);
            }
            let i = (r.head + r.len) % N;
            r.buf[i].write(v);
            r.len += 1;
            (Ok(()), r.rx.take())
        });
        wake(w);
        match res {
            Ok(()) => Poll::Ready(()),
            Err(v) => {
                this.v = Some(v);
                Poll::Pending
            }
        }
    }
}

pub struct RecvFuture<'a, T, const N: usize> {
    ch: &'a Channel<T, N>,
}

impl<T, const N: usize> Future for RecvFuture<'_, T, N> {
    type Output = T;
    fn poll(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<T> {
        let (v, w) = self.ch.ring.lock(|r| {
            if r.len == 0 {
                r.rx = Some(cx.waker().clone());
                return (None, None);
            }
            let v = unsafe { r.buf[r.head].assume_init_read() };
            r.head = (r.head + 1) % N;
            r.len -= 1;
            (Some(v), r.tx.take())
        });
        wake(w);
        match v {
            Some(v) => Poll::Ready(v),
            None => Poll::Pending,
        }
    }
}

/// Latest-value cell with one waiting task: `signal` overwrites, `wait` takes. Safe to signal from an
/// interrupt handler (e.g. "DMA done", "vblank").
pub struct Signal<T> {
    s: SpinMutex<(Option<T>, Option<Waker>)>,
}

impl<T> Default for Signal<T> {
    fn default() -> Self {
        Self::new()
    }
}

impl<T> Signal<T> {
    pub const fn new() -> Self {
        Self { s: SpinMutex::new((None, None)) }
    }

    pub fn signal(&self, v: T) {
        let w = self.s.lock(|s| {
            s.0 = Some(v);
            s.1.take()
        });
        wake(w);
    }

    pub fn try_take(&self) -> Option<T> {
        self.s.lock(|s| s.0.take())
    }

    pub fn wait(&self) -> SignalFuture<'_, T> {
        SignalFuture { s: self }
    }
}

pub struct SignalFuture<'a, T> {
    s: &'a Signal<T>,
}

impl<T> Future for SignalFuture<'_, T> {
    type Output = T;
    fn poll(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<T> {
        self.s.s.lock(|s| match s.0.take() {
            Some(v) => Poll::Ready(v),
            None => {
                s.1 = Some(cx.waker().clone());
                Poll::Pending
            }
        })
    }
}
