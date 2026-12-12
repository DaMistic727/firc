# kernelTcp relay ownership

Audited against upstream [424461c](https://github.com/hoaxisr/firc/tree/424461c1606d60e802f41e719d76be9e5d1bff8c).

## Current ownership

- The IPv4 listener in [stack.c](../../../src/tunvless/src/tunnel/stack.c) uses
  `SO_REUSEADDR`. Only the `own` loop arms it in `loop_open`. The accepting loop
  obtains `SO_ORIGINAL_DST`, rejects connections without a valid redirect, resolves
  FakeIP and either parks or opens the flow. `sock_open` allocates the connection in
  that loop and submits the dial to the shared connector queue.
- `STEER_TUN_THREADS` changes the number of TUN queues. The listener remains in
  loop 0. TUN session lookup is per thread and the kernel can send the two directions
  through different queues. The upstream comment on `worker_count` records a router
  regression from 292 to 12 Mbit/s with multiqueue. That old measurement is separate
  from this experiment.
- `connq_push`, connector completions and the per-loop eventfd already support
  delivery back to the session owner. `nodes_sweep` runs in every loop when the
  global node epoch changes. The node selection and connector queue locks remain
  on the connection setup path. Bulk payload can stay with the owner.
- `ctl_pass` currently consumes one close stream. It visits only that loop's live
  sockets and the global park queue before it sends each close acknowledgment.
  The backend applies late acknowledgments to outstanding close debt before
  newer commands. `kb_add` tracks kernel TCP bytes in thread-local counters. `bytes_report` currently
  runs on loop 0. Merely sharing the listener with more loops would change both
  close semantics and reported counters.

## Experiment

[The worker driver](../../../src/tunvless/tests/bench/kernel-workers.py) runs 1–4
copies of the same upstream build, each with a single loop, its own epoll instance
and a distinct redirect port. Only the first TUN has a destination route. In the
isolated client namespace an nftables NAT output chain assigns each new TCP flow
to one listener. Conntrack preserves that assignment for the lifetime of the flow.
This exercises the actual kernelTcp and VLESS TCP REALITY relay code per owner.
The experiment duplicates process-level memory, node state and connector pools,
so its RSS is a bound for this topology. A thread implementation needs its own
memory measurement. FakeIP and cross-owner control are outside this model.

The HTTPS preflight checks Vision's direction markers in the combined trace.
The timed trial verifies expected redirect counts and traffic on each listener
when enough connections are opened.

The comparison uses identical build hashes and workload parameters with two
layouts. The baseline uses the existing `STEER_TUN_THREADS=1..4` in a single
process. The experiment uses one process per listener. Compare rows of the same
worker count and check both the nft counters and the main-thread CPU for each
relay process. Concurrent duplex transfers need enough connections to keep all
owners busy. A single TCP stream remains on one owner.

The experimental PR can be reviewed and applied independently. To run it, pass
the directory containing `reality.py` from [P0-1 harness commit e6206e0](https://github.com/DaMistic727/firc/commit/e6206e0c9843e57abd5fea6decf6a2ad6f5d106d) through
`PYTHONPATH`:

```sh
benchmark=/absolute/path/to/p0-1/src/tunvless/tests/bench
args="--routing kernel --flow vision --profile clean --workers 1 2 3 4"
sudo env PYTHONPATH="$benchmark" python3 src/tunvless/tests/bench/kernel-workers.py \
  --xray /absolute/path/to/xray --build baseline=/absolute/path/to/tunvless \
  --output /tmp/kernel-workers --streams 16 --workload https --direction duplex $args
sudo python3 "$benchmark/reality.py" \
  --xray /absolute/path/to/xray --build baseline=/absolute/path/to/tunvless \
  --output /tmp/tun-workers --streams 16 --workload https --direction duplex $args
```

## Production design if the measurements justify it

1. Keep one TUN queue. Make the additional loops TCP-only and let worker 0
   continue to own the listener, original-destination checks and pending FakeIP
   lookup. Hand a socket and its resolved address to one owner before allocating
   a connection/session slot. Use a bounded queue and eventfd per additional
   owner. Select owners using available slots and preserve the existing admission
   and failure behavior under pressure.
2. Keep the table, epoll registrations, buffer accounting, deadlines and any
   eventual splice state on the owner. Reuse the connector completion protocol.
   Size total slots and descriptor budgets across workers. Align queue indices or
   place producer/consumer indices on separate cache lines where measurements on
   the target SoC show contention.
3. Preserve ordered close commands across the handoff boundary. A close needs
   to cover parked sockets, sockets queued for a worker and live sessions. Stop
   dispatching across a pending close fence, wake each owner and acknowledge to
   the backend only after all owners have reported their close counts. A worker
   exit must also retire its queue and sessions before completing a fence.
   Aggregate byte counters periodically rather than writing to common counters
   on every payload transfer.
4. Exercise FakeIP misses and denied destinations, concurrent prefix closes,
   connector completion during failover and shutdown, and FD exhaustion before
   enabling multiple workers. Run TUN, UDP, IPv6 and mixed-transport regression
   tests with both the default and opt-in layouts.

Per-worker `SO_REUSEPORT` listeners can remove the handoff syscall in a modern
kernel. They put destination lookup, close ordering, listener startup and
backpressure management on every worker. Upstream Linux added the option in 3.9,
so old Keenetic-class 3.4 kernels cannot be assumed to provide it. A shared
listener watched by several epoll instances likewise leaves the control work
and coordinated listener shutdown unresolved. The single-acceptor design works
with the mechanisms already used by tunvless. See the [Linux socket manual](https://man7.org/linux/man-pages/man7/socket.7.html).

## Results

Linux x86-64 and AArch64 Azure VMs. Median of three repetitions in each
layout. Four HTTPS uploads and four downloads ran together, at 32 MiB per
connection, through the same Xray and baseline tunvless binary. Throughput is
the sum of application upload and download goodput. RSS is in MiB. For the
sharded layout it is the sum of the processes' individual high-water marks.

| Owners or TUN queues | AArch64 existing Gbit/s | AArch64 sharded Gbit/s | AArch64 sharded CPU s/GiB | AArch64 sharded peak RSS | x86-64 existing Gbit/s | x86-64 sharded Gbit/s |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 4.24 | 4.01 | 1.68 | 6.80 | 2.34 | 2.14 |
| 2 | 4.16 | 4.35 | 1.80 | 12.07 | 2.44 | 2.68 |
| 3 | 4.19 | 5.22 | 1.48 | 16.99 | 2.50 | 2.64 |
| 4 | 4.45 | 5.04 | 1.44 | 21.76 | 2.41 | 2.82 |

The sharded trials recorded eight redirects on each repetition. The splits
for two, three and four listeners were 4/4, 3/2/3 and 2/2/2/2. Every receiving
owner consumed CPU time in the timed interval. The existing single process
changed only its TUN queues, and its main thread remained the TCP relay owner.
The measured three-owner AArch64 workload improved by 30% relative to one
sharded owner. The fourth owner brought higher memory cost and a lower median
rate on that runner. Separate processes and fixed run order make this a
capacity experiment. A compact threaded implementation and a real SoC
could produce a different scaling curve.
[Raw measurements and Linux jobs](https://github.com/DaMistic727/firc/actions/runs/48990812714).

ThreadSanitizer reported an existing redial fixture race between connector
increments and a plain read of `g_rd_connects`. The P0-3 test fix uses atomic
loads and resets of that counter. After the fix, `tunnelmatch` and
`ctlmapmatch` passed under ThreadSanitizer.
[Initial report](https://github.com/DaMistic727/firc/actions/runs/48990658019) ·
[Passing rerun](https://github.com/DaMistic727/firc/actions/runs/48990990394).

**GO for the sharding experiment. NO-GO for production multicore.** The
test confirmed flow distribution and a VM scaling opportunity. Embedded
memory and throughput, close ordering, and mixed-traffic behavior still
need evidence from a single-process candidate.
