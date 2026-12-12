import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from resources import ResourceSampler, cgroup_command, memory_stats


class ResourceTests(unittest.TestCase):
    def test_reads_kernel_metrics_without_adding_overlapping_fields(self):
        self.assertEqual(memory_stats("kernel 100\nsock 12\nslab 70\nfile 50\n"),
                         dict(kernel_bytes=100, sock_bytes=12, slab_bytes=70))
        with self.assertRaisesRegex(RuntimeError, "kernel"):
            memory_stats("sock 12\nslab 70\n")

    @unittest.skipUnless(Path("/proc/self/fd").is_dir(), "needs procfs")
    def test_resource_sampler_captures_descriptors_and_cgroup_fields(self):
        with TemporaryDirectory() as work:
            folder = Path(work)
            (folder / "memory.stat").write_text("kernel 100\nsock 12\nslab 70\n")
            (folder / "memory.peak").write_text("200\n")
            a, b = os.pipe()
            try:
                with ResourceSampler(folder, [os.getpid()]) as probe:
                    pass
                self.assertGreaterEqual(probe.samples, 2)
                self.assertGreaterEqual(probe.peaks["pipe_fds"], 2)
                self.assertEqual(probe.peaks["total_memory_peak_bytes"], 200)
            finally:
                os.close(a)
                os.close(b)

    def test_cgroup_command_passes_path_and_arguments_without_shell_interpolation(self):
        command = cgroup_command(Path("/group with spaces"), ["/tool path", "$literal"])
        self.assertEqual(command[-3:], ["/group with spaces", "/tool path", "$literal"])
