"""
Archetype 5: Cascading OOM

Aggressively allocates memory to trigger the Linux OOM (Out-Of-Memory) killer.
When the kernel OOM-kills other processes, this archetype demonstrates the
critical causal distinction: the aggressor is the root cause, not the victims.

Manifests as:
  - Rapid VmRSS growth in aggressor process
  - dmesg: "Out of memory: Kill process <victim_pid>" entries
  - Victim processes (selected by OOM killer based on oom_score_adj) die
  - Their services restart / become unavailable

Ground Truth:
  root_cause  = THIS process (the memory aggressor)
  victims     = processes OOM-killed by kernel (check dmesg)
  cascade_delay = 15-30s (depends on total RAM)
  out_degree  = 1-3 (kernel OOM killer typically kills 1-3 processes)

WARNING: This can genuinely destabilize the system. Use in a VM.
         Keep `safe_mode=True` (default) to stop before OOM killer fires.
"""

import ctypes
import mmap
import os
import threading
import time
from typing import Optional


class CascadingOomFault:
    """
    Allocates memory aggressively using mmap (MAP_ANONYMOUS) to bypass Python
    heap limits and force real physical page allocation. Optionally stops
    before the OOM killer fires (safe_mode=True) to demonstrate memory pressure
    without killing other processes.
    """

    def __init__(
        self,
        duration_sec: int = 60,
        growth_rate_mb: float = 20.0,
        safe_mode: bool = True,
        safe_threshold_pct: float = 80.0,
        **kwargs,
    ):
        self.duration_sec = duration_sec
        self.growth_rate_mb = growth_rate_mb
        self.safe_mode = safe_mode
        self.safe_threshold_pct = safe_threshold_pct  # stop if RAM usage > this %
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._mmaps: list[mmap.mmap] = []
        self._lock = threading.Lock()

    def _get_memory_usage_pct(self) -> float:
        """Read /proc/meminfo to get current memory usage percentage."""
        try:
            with open("/proc/meminfo") as f:
                lines = f.readlines()
            info = {}
            for line in lines:
                parts = line.split()
                if len(parts) >= 2:
                    key = parts[0].rstrip(":")
                    val = int(parts[1])
                    info[key] = val
            total = info.get("MemTotal", 1)
            available = info.get("MemAvailable", total)
            used = total - available
            return (used / total) * 100.0
        except Exception:
            return 0.0

    def _oom_loop(self) -> None:
        chunk_bytes = int(self.growth_rate_mb * 1024 * 1024)
        interval = 1.0

        while not self._stop_event.is_set():
            # Check safe mode threshold
            if self.safe_mode:
                usage_pct = self._get_memory_usage_pct()
                if usage_pct >= self.safe_threshold_pct:
                    print(
                        f"\n  [SAFE MODE] Memory at {usage_pct:.1f}% — "
                        f"stopping before OOM killer fires"
                    )
                    break

            try:
                # mmap anonymous memory — forces real physical allocation
                m = mmap.mmap(-1, chunk_bytes)
                # Touch every page to force fault-in
                m.write(b"\xDE" * min(chunk_bytes, 4096))
                m.seek(0)
                with self._lock:
                    self._mmaps.append(m)
            except (mmap.error, MemoryError, OSError):
                # Allocation failed — we may be close to OOM
                if not self.safe_mode:
                    # Let OOM killer take over
                    pass
                else:
                    break

            self._stop_event.wait(timeout=interval)

    def run(self) -> list[int]:
        """Start the OOM aggressor thread. Returns [pid] of this process."""
        self._stop_event.clear()
        if self.safe_mode:
            print(
                f"  [INFO] Safe mode ON — will stop at {self.safe_threshold_pct:.0f}% RAM usage\n"
                f"  [INFO] Set --safe-mode=false to allow actual OOM (VM only!)"
            )
        else:
            print(
                "  [WARN] Safe mode OFF — this WILL trigger the OOM killer!\n"
                "  [WARN] Only run inside a VM."
            )

        self._thread = threading.Thread(
            target=self._oom_loop,
            daemon=True,
            name="oom_aggressor",
        )
        self._thread.start()
        return [os.getpid()]

    def cleanup(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
        with self._lock:
            for m in self._mmaps:
                try:
                    m.close()
                except Exception:
                    pass
            self._mmaps.clear()
