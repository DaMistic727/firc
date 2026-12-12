# Vision direct TCP splice experiment

Source snapshot [424461c](https://github.com/hoaxisr/firc/tree/424461c1606d60e802f41e719d76be9e5d1bff8c).

## Boundaries in the current data path

- With `kernelTcp`, `stack.c` accepts a NAT-redirected client socket. The upload
  starts in `sock_read` and passes through `upstream_send` into the dialer. The
  download goes through `drain_conn_reads`, `downstream_pump`, VLESS delivery and
  `emit_sock`. A partial client write is queued in `c->rtx` until `sock_flush`.
  Even in Vision direct mode those socket legs copy payload via userspace. TUN
  mode has no accepted client TCP socket to splice.
- For upload, `vl_send` enables TX direct only after sending the terminal Vision
  frame. `c->early` must be empty and any transport output must have reached the
  socket before a relay can bypass the dialer. For download, `vl_deliver` parses
  the VLESS response and the Vision command, including all content and padding
  of the Direct frame. `tr_link_read` then returns the TLS record-buffer bytes
  via `tls13_take_pending` before it reads the raw socket. Both that tail and
  `c->rtx` must arrive ahead of the first spliced bytes.
- TCP finalmask can transform data even after Vision switches direction.
  `tr_lk_send` and `tr_lk_recv` still use `fm_send` and `fm_recv`, and
  `splice_top` in `fmlink.c` skips only layers marked bypassable. Start with
  unmasked, unframed TCP and exclude VLESS encryption, mux, UDP and other
  transports. Require the exact Vision direction flag and a drained buffer
  before moving that direction. TLS handshake and REALITY verification stay on
  their existing path.
- `trdial.c` currently restores blocking mode on the node socket. Linux
  `SPLICE_F_NONBLOCK` applies to the pipe operations. A relay needs to make
  socket calls nonblocking too, including a partial handoff while the opposite
  direction still uses buffered transport. Treat changing that socket mode as a
  separate correctness problem. See the [Linux splice manual](https://man7.org/linux/man-pages/man2/splice.2.html).

## Experiment

Compile the standalone relay on Linux and run it against preconnected loopback
TCP socket pairs. Both modes use one level-triggered epoll loop. Each direction
can make progress while its reverse leg is backpressured. The pipe holds the
unsent byte count after a short splice. The relay waits for destination
writability while pending data remains. Source FIN is forwarded only after its
leg drains. EINTR retries the actual operation and ECONNRESET fails the trial.

```sh
cd src/tunvless/tests/bench
cc -std=c11 -O2 -Wall -Wextra -Werror -pedantic splice-relay.c -o /tmp/splice-relay
python3 splice.py /tmp/splice-relay --size 268435456 --duplex --repeat 5
python3 splice.py /tmp/splice-relay --size 67108864 --flows 8 --repeat 5
python3 splice.py /tmp/splice-relay --size 262147 --flows 8 --duplex \
  --stall-ms 150 --sockbuf 4096 --verify --repeat 1
python3 splice.py /tmp/splice-relay --size 8193 --flows 128 --duplex --verify --repeat 1
python3 splice.py /tmp/splice-relay --reset --repeat 1
```

The driver checks bytes received, direction-specific payload hashes in stress
mode, exact counts of copied and spliced bytes, clean EOF and reset behavior.
Relay CPU comes from child process rusage. Throughput includes the Python
generator, both TCP legs and any intentional stall. Driver CPU and measured
pipe capacities are recorded to help interpret the comparison. A direction
that silently fell back to copying invalidates a pure splice result.

## Cost and production gate

A pipe per active direction adds two FDs. Two pipes per connection add 4,000
FDs at 1,000 active bidirectional flows. At a 64 KiB pipe capacity that is up
to 125 MiB of nominal queued capacity across 2,000 pipes. Pipe capacity is a
queue limit. Its actual resident kernel memory, socket queues and metadata
are distinct from process RSS. On older Linux the pipe-size default depends
on page size and per-user limits. See the [Linux pipe manual](https://man7.org/linux/man-pages/man7/pipe.7.html).

If an end-to-end router A/B warrants an implementation, start with a bounded
pool of lazy per-worker pipes. Return a pipe when it drains, retaining it
only while the destination is blocked. Run the existing buffered path when
no pipe is available. If pipe-to-socket splice fails as unsupported after
source bytes have entered the pipe, drain those bytes through the buffered
path before reading the socket again. A real error resets only its own
connection. Keep idle, half-close, shutdown, byte accounting and failover
on the owning loop.

Require per-direction Vision transition and coalesced TLS-tail tests, tests
with blocked clients and nodes, mixed transports and failover, descriptor
and pipe pressure, and before/after CPU, speed, latency and kernel memory
on the target kernel before enabling the fast path.

## Results

Linux 7.0.0 Azure runners, median of five repetitions per mode. Each trial
delivered 512 MiB in total. The relay counted every successful splice byte.
The generator ran on the same VM and the loopback result includes its cost.

| Runner | Workload | Buffered Gbit/s | Splice Gbit/s | Buffered CPU s/GiB | Splice CPU s/GiB |
| --- | --- | ---: | ---: | ---: | ---: |
| x86-64 | 1 duplex connection | 18.06 | 17.89 | 0.477 | 0.134 |
| x86-64 | 8 one-way connections | 18.33 | 18.34 | 0.470 | 0.230 |
| AArch64 | 1 duplex connection | 22.55 | 15.13 | 0.306 | 0.175 |
| AArch64 | 8 one-way connections | 18.48 | 16.44 | 0.345 | 0.269 |

The CPU reduction on ARM came with a lower end-to-end loopback rate. The
duplex driver CPU rose from 0.190 s to 0.284 s, so the benchmark cannot
attribute the throughput difference to the relay alone. The relay used
64 KiB pipes and tracked 3 versus 7 relay FDs for one duplex flow, including
the epoll FD. For eight one-way connections, peak nominal pipe capacity was
1 MiB and tracked FDs were 17 versus 49. All completed splice trials
delivered their entire payload via splice, with zero fallbacks.

On both Linux runners, ASan and UBSan runs passed the 8-flow duplex
backpressure test, the 128-flow digest/half-close stress test and abortive
close checks in both relay modes. The backpressure test observed
destination `EAGAIN` and partial writes. The raw trials and logs are in
[GitHub Actions](https://github.com/DaMistic727/firc/actions/runs/48989942900).

**GO for the isolated experiment. NO-GO for production integration.** These
VM data establish a CPU hypothesis and quantify the FD tradeoff. An end-to-end
Vision A/B under embedded resource limits is the outstanding decision point.
