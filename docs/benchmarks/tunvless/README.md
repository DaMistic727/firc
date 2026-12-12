# VLESS TCP REALITY benchmark

This lab compares builds of the same tunvless program. The client namespace
contains tunvless and the load generators. A forwarding namespace shapes the
path to a local Xray on the server side. HTTPS and iperf3 origins live with Xray.
There are no public endpoints or default routes in the lab. Xray accepts only
the test destination ports and keys are generated for each invocation.

## Run

Use Linux with root, TUN, network namespaces and netem. Install Python 3.11+,
iproute2, nftables, ethtool, OpenSSL, curl and iperf3 with `--bidir` support.
Strace is needed for syscall-count runs and taskset for optional CPU affinity.
Choose the same compiler flags and dependencies for both binaries. Build the
upstream snapshot first, before editing production sources. Use the same
verified Xray binary throughout. The Linux lab used
[Xray v26.11.9](https://github.com/XTLS/Xray-core/releases/tag/v26.11.9).

```sh
make -C src/tunvless fetch
make -C src/tunvless -j4 CFLAGS_EXTRA=-Werror
sudo python3 src/tunvless/tests/bench/reality.py \
  --xray /absolute/path/to/xray --build 424461c=src/tunvless/out/tunvless \
  --output /tmp/firc-reality-baseline --profile clean --mib 32 --repeat 3
```

Pass a second `--build <commit>=<binary>` to alternate baseline and candidate
in the same invocation. The output directory must be new. For WAN A/B, choose
one or more of `--profile wan loss slow`. Use `--workload https` and
`--workload iperf` to run a narrower matrix. For a sustained session, set
`--workload iperf --duration 300`. For short connections, choose
`--workload short --requests 1000`. Use `--idle 0 128` to test with and without
128 established HTTPS sessions alongside the measured load. Use short runs
for idle scenarios. Baseline tunvless expires quiet connections after 120 s.
The holder watches for closure and fails if a session expires during the trial.
Start with a
small matrix when validating a new lab. On shaped links, choose `--mib` and
`--timeout` for the total payload across simultaneous streams.

| Profile | RTT added | Loss per direction | Rate per direction |
| --- | ---: | ---: | ---: |
| clean | 0 ms | 0% | unlimited |
| wan | 40 ms | 0% | 1,000 Mbit/s |
| loss | 40 ms | 0.1% | 200 Mbit/s |
| slow | 100 ms | 0.5% | 40 Mbit/s |

The shaped profiles disable TSO, GSO and GRO on the veth link ends, so netem
applies loss after segmentation. The TUN device retains whatever offload
tunvless negotiated and reports it at startup. Loss is stochastic. Use
repetitions with unchanged profile parameters. Record CPU affinity and host
load if they are controlled for the benchmark.

## Read the results

```sh
python3 src/tunvless/tests/bench/summary.py /tmp/firc-reality-baseline/results.jsonl \
  --baseline 424461c
python3 -m unittest discover -s src/tunvless/tests/bench -v
```

- `metadata.json` records kernel, CPU, binary SHA-256, tools, arguments and
  profiles. `results.jsonl` contains one row per completed repetition.
  Failures are listed separately in `failures.jsonl`. Use `--keep-going`
  to continue the matrix and still return a failing exit status.
  A separate HTTPS preflight checks Vision's TX and RX Direct transitions,
  and checks that kernelTcp passed the NAT redirect. The timed daemon runs
  with tracing disabled.
- HTTPS download checks the body length. HTTPS upload checks the received
  SHA-256 against the source payload. HTTPS duplex uses simultaneous uploads
  and downloads, one connection per direction per requested stream pair.
  iperf3 uses native bidirectional mode by default and counts receive bytes
  on each side. The optional split mode is described below. Raw iperf3 has no inner TLS and therefore remains in the outer
  REALITY-encrypted path even with Vision configured.
- Each repetition starts a fresh tunvless instance, warms up with a separate
  transfer and measures application payload goodput over the client wall-clock
  interval. For iperf3 this includes connection setup and results exchange.
  The original iperf3 reports are retained for direction-specific timing.
  CPU per GiB uses the
  sum of user and system CPU time consumed by tunvless. Its system CPU is also
  reported separately. Host system time and softirq are whole-host deltas.
  Client and server TCP retransmit counters cover traffic in their respective
  namespaces. The qdisc snapshots are direction-specific on the forwarding
  hop.
- RSS before and after the transfer and `VmHWM` are process memory. `VmHWM`
  includes startup and warmup. Kernel socket, TUN and pipe memory is outside
  RSS. CPU tick resolution limits the accuracy of very short samples.
- Short-connection latency measures complete HTTPS requests. Those trials
  report request rate and tunvless CPU time per completed request. Bulk cases
  report a separate serial HTTPS probe after the timed transfer, with
  nearest-rank p50, p95 and p99. Keep enough samples for tail estimates.
  `--syscalls` repeats the trial under strace and keeps those counts out
  of the ordinary throughput summary.

The archive allows Linux cloud validation. Run throughput comparisons on
the target SoC with independent load generation before using a result to
estimate router performance. For an AmneziaWG comparison, apply the same
directional shaping and workload on a host with a suitable kernel module
and include kernel CPU and memory in both comparisons.

## Existing coverage

The lab reuses `vision-origin.py` from the Xray interoperability suite. The
existing `bench-tunnel.sh` measures a fake VLESS sender without TLS.
`hy2-speed.sh` compares Hysteria2 across a shaped line. `tests/bench/measure.sh`
samples router CPU around an iperf3 invocation. The repository's DNS benchmark
reports concern resolver and netfilter performance.

The upstream [node speed test](https://github.com/hoaxisr/firc/pull/37) and
[kernelTcp default discussion](https://github.com/hoaxisr/firc/pull/44) cover
different entry points. The active [health-selection PR](https://github.com/hoaxisr/firc/pull/56)
and [bandwidth-selection PR](https://github.com/hoaxisr/firc/pull/57) change
how the software selects nodes, while this lab holds the node fixed.

The current implementation already has TUN offload, reused per-loop scratch,
and a bounded live connection table with reclamation after bursts. The lab
keeps those paths in the baseline. The open control protocol issue and the
closed tunnel device limit and XHTTP issues do not describe the same
relay hot path. [Control protocol #45](https://github.com/hoaxisr/firc/issues/45) ·
[Tunnel device limit #20](https://github.com/hoaxisr/firc/issues/20) ·
[XHTTP padding #22](https://github.com/hoaxisr/firc/issues/22).

## Captured baseline

Production snapshot [424461c](https://github.com/hoaxisr/firc/tree/424461c1606d60e802f41e719d76be9e5d1bff8c).
The workflow checked the production source, build scripts and Makefile
against this SHA before running. The Ubuntu Linux x86-64 and AArch64 runners
are Azure VMs. The results describe these VMs.

The worker run also validated 100 sequential short HTTPS requests, a four-MiB
HTTPS download with 16 established idle connections, a separate traced
repetition, and a bidirectional encrypted iperf3 run with loss. The traced
download issued 765 tunvless syscalls on x86-64 and 761 on AArch64. The run
records the strace summary separately from the ordinary throughput samples.
[Raw smoke and worker data](https://github.com/DaMistic727/firc/actions/runs/48990812714).

All 24 shaped cases completed across the two runners, covering WAN, loss,
and slow, at one and four HTTPS stream pairs with zero or 16 idle sessions.
As an example, the AArch64 Vision/kernelTcp runs at four stream pairs and
zero idle connections reported these aggregate rates. Each row is a single
smoke repetition, so it only illustrates the workload at the specified profile.

| Profile | Aggregate HTTPS goodput | tunvless CPU s/GiB |
| --- | ---: | ---: |
| wan | 240.0 Mbit/s | 2.88 |
| loss | 53.0 Mbit/s | 2.88 |
| slow | 6.6 Mbit/s | 5.12 |

[Raw netem results](https://github.com/DaMistic727/firc/actions/runs/48989942900).
That CI run also recorded an iperf3 3.16 multi-stream duplex results-exchange
failure on the TUN route. A failed trial stays outside the throughput summary.

### Clean HTTPS matrix

All 288 trials passed. Each VM covered both routing modes, both REALITY
modes, download, upload and duplex, and 1, 4, 8 and 16 concurrent streams
with three repetitions. Each connection transferred 16 MiB. The table
shows AArch64 medians for four simultaneous uploads and four downloads.

| Routing | REALITY mode | Aggregate HTTPS goodput | tunvless CPU s/GiB | Peak RSS |
| --- | --- | ---: | ---: | ---: |
| TUN | Vision | 4.27 Gbit/s | 1.52 | 7.41 MiB |
| TUN | Encrypted TCP | 4.22 Gbit/s | 1.68 | 7.38 MiB |
| kernelTcp | Vision | 3.92 Gbit/s | 1.36 | 6.82 MiB |
| kernelTcp | Encrypted TCP | 4.25 Gbit/s | 1.36 | 6.77 MiB |

[Raw HTTPS, iperf3 and netem matrix](https://github.com/DaMistic727/firc/actions/runs/48991104193).

### iperf3 results exchange under duplex load

With iperf3 3.16, both VMs completed every clean unidirectional case and every
native duplex case with one stream per direction. Of 96 clean iperf3 trials,
73 returned valid results. The 23 failures were native duplex with multiple
streams. On iperf3 3.22.1, the direct TCP control passed at all four stream
counts on both VMs. The REALITY control completed with one stream per direction.
All 24 native REALITY trials at 4, 8 and 16 streams reached the 16-second
runner deadline across both routing and REALITY modes. This isolates the
observation to the tunneled workload in this lab. The responsible component
and failure mechanism remain unconfirmed. Failed trials have no goodput row.

Use `--iperf-duplex split` to run a forward client and a reverse client
concurrently on two local ports. Each client reports its own receiver byte
count. The clients launch concurrently. The lab records each client's raw
intervals without estimating their exact overlap. The output preserves both
reports and identifies the duplex method
so the summary cannot mix it with native `--bidir` trials.
[iperf3 3.22.1 control](https://github.com/DaMistic727/firc/actions/runs/48991704813).

The split mode passed all 16 clean Vision trials at 1, 4, 8 and 16 streams
per direction on both routing modes and both VMs, with one repetition.
At four streams on AArch64, kernelTcp reached 2.25 Gbit/s download and
2.31 Gbit/s upload. At one stream per direction, the TUN route fell to
70 Mbit/s download while it uploaded at 4.46 Gbit/s on the same VM.
That asymmetry also appeared on x86-64. The TUN loop drains a batch of
client traffic and flushes uploads before it services node reads. This is
a candidate for a follow-up profile of the unbalanced workload.
[Upload and read order in stack.c](https://github.com/hoaxisr/firc/blob/424461c1606d60e802f41e719d76be9e5d1bff8c/src/tunvless/src/tunnel/stack.c#L4254).

The same job allowed up to 47 seconds for the native warmup with four
streams per direction and isolated the iperf server per trial. Two of the
four native trials completed. On AArch64 TUN and x86-64 kernelTcp, iperf3
exited at warmup with `unable to receive results`. The two-job run remains
red for those native cases. [Split and extended native iperf3 logs](https://github.com/DaMistic727/firc/actions/runs/49003397255).
