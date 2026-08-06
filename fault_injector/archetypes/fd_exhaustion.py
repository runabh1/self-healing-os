"""
Archetype 3: FD Exhaustion

Leaks file descriptors at a configurable rate by opening files/sockets
without closing them. Manifests as:
  - Rapidly growing fd count in /proc/<pid>/fdinfo
  - EMFILE errors in other processes sharing the same cgroup once the
    per-process ulimit is approached (soft default: 1024 on most systems)

Ground Truth:
  root_cause  = THIS process (the fd leaker)
  victims     = co-located services in the same cgroup that can no longer
                open new file descriptors
  cascade_delay = 10-20s (depends on ulimit headroom)
  out_degree  = N_cgroup_siblings
"""

import os
import socket
import tempfile
import threading
import time
from typing import Optional


class FdExhaustionFault:
    """
    Opens file descriptors (alternating: files and sockets) without
    closing them. Tracks the open fd objects to prevent GC closing them.
    """

    def __init__(
        self,
        duration_sec: int = 90,
        leak_rate_per_sec: int = 50,
        **kwargs,
    ):
        self.duration_sec = duration_sec
        self.leak_rate_per_sec = leak_rate_per_sec
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # Keep references alive (GC would close them otherwise)
        self._open_fds: list = []
        self._tmpdir = tempfile.mkdtemp(prefix="fd_exhaust_")

    def _leak_loop(self) -> None:
        interval = 1.0 / max(1, self.leak_rate_per_sec)
        tick = 0

        while not self._stop_event.is_set():
            try:
                if tick % 2 == 0:
                    # Open a real file
                    path = os.path.join(self._tmpdir, f"leak_{tick}.tmp")
                    f = open(path, "wb")
                    f.write(b"x")
                    # Intentionally NOT closing — that's the leak
                    self._open_fds.append(f)
                else:
                    # Open a socket (TCP)
                    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    # Do NOT connect or close — just hold the fd
                    self._open_fds.append(s)
            except (OSError, PermissionError):
                # Hit the fd limit — stop trying but keep existing leaks
                self._stop_event.wait(timeout=1.0)
                continue

            tick += 1
            self._stop_event.wait(timeout=interval)

    def run(self) -> list[int]:
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._leak_loop,
            daemon=True,
            name="fd_leaker",
        )
        self._thread.start()
        return [os.getpid()]

    def cleanup(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)

        # Close all leaked fds
        for fd_obj in self._open_fds:
            try:
                fd_obj.close()
            except Exception:
                pass
        self._open_fds.clear()

        # Clean up temp files
        import shutil
        try:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
        except Exception:
            pass
