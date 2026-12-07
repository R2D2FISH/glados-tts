# k210-sched

Thin async scheduler for the K210's two harts. No heap, no OS, no dependencies beyond `k210-rt`.

Status (2026-10-16): verified on QEMU `virt` with 2 harts (6/6 runs clean) and on the Maix Dock
(`dualtest` ISP-loaded via boot2, 3/3 runs clean, all five checks).
2026-10-19 (requests from the SM64 port): Timer slots carry a generation, fixing a lost wake when two
Timers were pending on one hart; Ticker catch-up; executor diagnostics. `dualtest` checks 6-9 cover them:
board 6/6 runs clean, all nine checks (QEMU 3/3). The IPI round trip is now 4.9-5.0 us (~1930 cycles):
the k210-rt trap entry saves every register in both FP widths (see its README entry); the diagnostics
themselves cost ~60 cycles per round trip.

## Model

- **One executor per hart.** `spawn(fut)` puts a task on the calling hart; `run()` polls that hart's
  ready tasks forever and sleeps in `wfi` when none is ready. Tasks never migrate. Up to 32 tasks per
  hart; their futures live in a 32 KiB bump arena per hart (tasks are meant to be long-lived loops).
- **Wakes cross harts cheaply.** A waker is a (hart, slot) id. Waking sets a bit in the owner's ready
  mask; if the owner is the other hart it also gets an IPI (CLINT msip).
- **Hart 1 start:** `start_hart1(entry)` from hart 0. `entry` runs on hart 1's own 64 KiB stack
  (`.stack1`, size via `_stack1_size` in memory.x) and normally spawns its tasks and calls `run()`.

```rust
fn main() -> ! {
    k210_sched::time::init(k210::sysctl::cpu_hz() as u64 / 50); // mtime rate on the K210
    k210_sched::start_hart1(hart1);
    k210_sched::spawn(game_loop());
    k210_sched::run()
}

fn hart1() -> ! {
    k210_sched::spawn(raster_loop());
    k210_sched::run()
}
```

## API

| Item | Use |
|---|---|
| `spawn(fut)`, `spawn_named(name, fut)`, `run() -> !` | tasks on the calling hart (`spawn` names a task after its future's type) |
| `block_on(fut)` | run one future to completion without an executor (start-up, tests) |
| `yield_now().await` | let this hart's other ready tasks run |
| `hart_id()`, `start_hart1(fn() -> !)` | re-exported from `k210-rt` |
| `sync::Channel<T, N>` | bounded queue: `send(v).await`, `recv().await`, `try_send`, `try_recv` (the `try_` calls are safe in interrupt handlers). Any number of senders/receivers; one waiting task per side at a time |
| `sync::Signal<T>` | latest value, one waiter: `signal(v)` (also from interrupt handlers), `wait().await`, `try_take` |
| `sync::SpinMutex<T>` | `lock(\|v\| ...)`: short critical sections shared by both harts and interrupt handlers (interrupts masked while held, no awaiting inside) |
| `sync::critical(f)` | run `f` with this hart's interrupts masked |
| `time::init(hz)`, `now()`, `us_to_ticks`, `ticks_to_us` | CLINT `mtime` |
| `time::sleep_us(us).await`, `time::Timer::at(t)` | per-hart `mtimecmp` interrupts, 16 pending timers per hart (any number of users) |
| `time::Ticker::every_us(us)` / `next().await` | drift-free fixed rate (e.g. 30 Hz game ticks); counts skipped ticks in `missed` |
| `Ticker::catch_up(n)`, `behind()` | keep up to `n` missed ticks (they complete back to back) instead of skipping them: for consumers that need several ticks per unit of work |
| `exec::tasks(hart, f)`, `exec::current(hart)`, `exec::ready_mask(hart)` | diagnostics, readable from either hart: per-task name, polls, longest and total poll time; the task a hart is polling right now and for how long (a watchdog on the other hart can name a task that never awaits) |
| `exec::set_slow_poll(limit_us, hook)` | `hook(task, ticks)` after any single poll that ran `limit_us` or longer (print, or panic as a debug assert) |

Interrupts: `run()` enables software, timer and external interrupts on its hart. Route a PLIC source
to a hart by calling `k210::irq::init()` and `k210::irq::register(..)` on that hart (one context per
hart); a handler typically does `SIGNAL.signal(..)` or `CHANNEL.try_send(..)` to wake a task.

## Patterns for a game/render split

- Display lists: two (or three) static buffers and two channels: `free: Channel<usize, 3>` (render ->
  game, buffer index done) and `ready: Channel<usize, 3>` (game -> render, buffer index to draw). The
  game task awaits `free.recv()`, fills the buffer, `ready.send(i)`; the render task the reverse. N64
  `OSMesgQueue` maps onto `Channel<u32, N>` one to one (`osSendMesg` with BLOCK = `send().await`,
  NOBLOCK = `try_send`).
- Vblank / LCD DMA done: a `Signal<()>` signalled from the DMA interrupt.
- Screen bands across both harts: per-band `Channel` of work items, and a `Channel<(), 2>` per hart for
  "band done".

## Measured on the board (dualtest, 2026-10-16)

1. **Hart 1 start under ISP/boot2:** works; hart 1 is already alive when hart 0 first checks (0 us).
2. **Cache coherence:** 512 KiB written by hart 1 with plain cached stores, read by hart 0: 0 words wrong
   (3 runs). Shared data can stay in ordinary cached memory.
3. **IPI round trip** (channel ping-pong, 10k rounds): 3.45 us, ~1347 cycles.
4. **mtime = cpu / 50:** 7.8 MHz at 390 MHz; mcycle and mtime agree (1347 cycles / 3.45 us = 390 MHz).
   10 x 10 ms sleeps took 100.031 ms while hart 1's 1 kHz Ticker counted exactly 100.
