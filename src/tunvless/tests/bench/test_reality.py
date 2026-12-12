from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
import unittest

from reality import IPERF_DOWNLOAD_PORT, IPERF_PORT, Lab, checked_iperf, latency, strace_calls
from summary import estimate, groups


class MetricsTests(unittest.TestCase):
    def test_iperf_counts_receiver_bytes_per_direction(self):
        result = {"end": {"sum_sent": {"bytes": 42}, "sum_received": {"bytes": 40},
                          "sum_received_bidir_reverse": {"bytes": 30}}}
        self.assertEqual(checked_iperf(result, "duplex"), (40, 30))
        self.assertEqual(checked_iperf(result, "download"), (0, 40))
        self.assertEqual(checked_iperf(result, "upload"), (40, 0))

    def test_iperf_refuses_empty_or_failed_direction(self):
        with self.assertRaises(ValueError):
            checked_iperf({"end": {"sum_received": {"bytes": 0}}}, "download")
        with self.assertRaisesRegex(ValueError, "test failed"):
            checked_iperf({"error": "test failed"}, "duplex")

    def test_nearest_rank_latency(self):
        data = [ms / 1000 for ms in range(100, 0, -1)]
        self.assertEqual(latency(data), {"p50_ms": 50, "p95_ms": 95, "p99_ms": 99})

    def test_strace_total_ignores_optional_usecs_per_call(self):
        heading = "% time     seconds  usecs/call     calls    errors syscall\n"
        for total in ("100.00    0.004657           6       765         4 total",
                      "100.00    0.004657                   765         4 total"):
            self.assertEqual(strace_calls(heading + total), 765)

    def test_duplex_starts_independent_upload_and_download_together(self):
        lab = Lab.__new__(Lab)
        lab.args = SimpleNamespace(iperf_duplex="split", duration=3)
        ready = Barrier(2)

        def iperf(direction, streams, seconds, folder, warm, port, suffix):
            self.assertEqual((streams, seconds, warm, suffix), (4, 3, False, "-" + direction))
            ready.wait(timeout=2)
            if direction == "upload":
                self.assertEqual(port, IPERF_PORT)
                return 100, 0
            self.assertEqual(direction, "download")
            self.assertEqual(port, IPERF_DOWNLOAD_PORT)
            return 0, 200

        lab.iperf = iperf
        self.assertEqual(lab.workload("iperf", "duplex", 4, Path(".")), (100, 200, None))

    def test_summary_separates_split_duplex_from_native(self):
        native = dict(workload="iperf", direction="duplex", build="base", traced=False)
        split = dict(native, iperf_duplex="split")
        self.assertEqual({key[-3] for key in groups([native, split])}, {"native", "split"})

    def test_strace_refuses_incomplete_output(self):
        with self.assertRaisesRegex(ValueError, "missing its header or total"):
            strace_calls("")

    def test_summary_separates_strace_and_builds(self):
        a = dict(build="a", traced=False, peak_rss_kib=120, latency={"p50_ms": 10})
        b = dict(a, traced=True, peak_rss_kib=1000)
        c = dict(a, build="b")
        d = dict(a, peak_rss_kib=140, latency=None)
        cases = groups([a, b, c, d])
        self.assertEqual(len(cases), 3)
        ordinary = next(rows for key, rows in cases.items() if key[-2:] == ("a", False))
        self.assertEqual(estimate(ordinary, "p50_ms"), 10)
        self.assertEqual(estimate(ordinary, "peak_rss_kib"), 130)
        self.assertIsNone(estimate(ordinary, "p95_ms"))


if __name__ == "__main__":
    unittest.main()
