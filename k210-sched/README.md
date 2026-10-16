# k210-sched

Thin async scheduler for the K210's two harts. No heap, no OS, no dependencies beyond `k210-rt`.

Status (2026-10-16): logic verified on QEMU `virt` with 2 harts (`dualtest --features qemu`, 6/6 runs
clean). **Not yet run on the board**: two hardware facts are still open (see below), so treat the API as
settled and the hart-1 start-up path as provisional.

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
| `spawn(fut)`, `run() -> !` | tasks on the calling hart |
| `block_on(fut)` | run one future to completion without an executor (start-up, tests) |
| `yield_now().await` | let this hart's other ready tasks run |
| `hart_id()`, `start_hart1(fn() -> !)` | re-exported from `k210-rt` |
| `sync::Channel<T, N>` | bounded queue: `send(v).await`, `recv().await`, `try_send`, `try_recv` (the `try_` calls are safe in interrupt handlers). Any number of senders/receivers; one waiting task per side at a time |
| `sync::Signal<T>` | latest value, one waiter: `signal(v)` (also from interrupt handlers), `wait().await`, `try_take` |
| `sync::SpinMutex<T>` | `lock(\|v\| ...)`: short critical sections shared by both harts and interrupt handlers (interrupts masked while held, no awaiting inside) |
| `sync::critical(f)` | run `f` with this hart's interrupts masked |
| `time::init(hz)`, `now()`, `us_to_ticks`, `ticks_to_us` | CLINT `mtime` |
| `time::sleep_us(us).await`, `time::Timer::at(t)` | per-hart `mtimecmp` interrupts, 16 pending timers per hart |
| `time::Ticker::every_us(us)` / `next().await` | drift-free fixed rate (e.g. 30 Hz game ticks); counts skipped ticks in `missed` |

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

## Open on hardware (dualtest on the board answers both)

1. **ISP boot:** under ISP the ROM holds hart 1; `start_hart1` sends it an IPI and expects it to enter
   the image at 0x8000_0000 (it does when booted from flash). If `dualtest` reports that hart 1 did not
   start, the next step is to read the boot ROM over the link and follow its hart-1 loop.
2. **Cache coherence between the harts:** the design assumes the two L1 data caches are coherent. The
   bulk test (512 KiB written by hart 1 with plain stores, read by hart 0) fails if they are not; then
   shared data moves to the uncached alias.

Also to measure there: IPI round-trip latency (ping-pong) and the `mtime` rate (cpu / 50 expected).
