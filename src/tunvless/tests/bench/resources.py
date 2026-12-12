"""Measure cgroup-v2 kernel charges and live relay descriptors during a trial."""

from contextlib import contextmanager
import os
from pathlib import Path
import threading
import uuid

PERIOD_S = 0.05
KERNEL_FIELDS = ("kernel", "sock", "slab")


@contextmanager
def process_cgroup(root):
    path = root / ("firc-bench-" + uuid.uuid4().hex)
    path.mkdir()
    try:
        if not (path / "memory.stat").is_file() or not (path / "memory.peak").is_file():
            raise RuntimeError(f"cgroup v2 memory controller is not enabled under {root}")
        yield path
    finally:
        path.rmdir()


def cgroup_command(path, command):
    # The same process enters the cgroup before it execs tunvless or taskset.
    return ["sh", "-ec", 'printf "%s\\n" "$$" > "$1/cgroup.procs"; shift; exec "$@"',
            "move-to-cgroup", os.fspath(path), *command]


def memory_stats(text):
    fields = dict(line.split() for line in text.splitlines())
    missing = set(KERNEL_FIELDS) - fields.keys()
    if missing:
        raise RuntimeError(f"cgroup memory.stat lacks {', '.join(sorted(missing))}")
    return {f"{key}_bytes": int(fields[key]) for key in KERNEL_FIELDS}


class ResourceSampler:
    def __init__(self, path, pids):
        self.path = path
        self.pids = pids
        self.peaks = {}
        self.samples = 0
        self.error = None
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.sample_loop)

    def sample(self):
        values = memory_stats((self.path / "memory.stat").read_text())
        values.update(total_memory_peak_bytes=int((self.path / "memory.peak").read_text()),
                      fds=0, pipe_fds=0, socket_fds=0)
        for pid in self.pids:
            for fd in Path(f"/proc/{pid}/fd").iterdir():
                try:
                    target = os.readlink(fd)
                except FileNotFoundError:
                    continue
                values["fds"] += 1
                values["pipe_fds"] += target.startswith("pipe:")
                values["socket_fds"] += target.startswith("socket:")
        for key, value in values.items():
            self.peaks[key] = max(value, self.peaks.get(key, 0))
        self.samples += 1

    def sample_loop(self):
        try:
            while not self.done.wait(PERIOD_S):
                self.sample()
        except (OSError, RuntimeError, ValueError) as error:
            self.error = error

    def __enter__(self):
        self.sample()
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.done.set()
        self.thread.join()
        if exc_type is None:
            if self.error is not None:
                raise self.error
            self.sample()

    def result(self):
        return dict(sample_interval_s=PERIOD_S, samples=self.samples, sampled_peaks=self.peaks)
