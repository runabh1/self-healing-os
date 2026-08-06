"""
Archetype 1: Memory Leak

Simulates a process that continuously allocates memory at a configurable rate
without freeing it. Designed to trigger:
  - Rising VmRSS in /proc/<pid>/status
  - Increasing anomaly score on the 'memory_growth_rate' feature
  - Potential OOM killer involvement if left running long enough

Ground Truth:
  root_cause  = THIS process (self)
  victims     = none initially; OOM-adjacent processes if prolonged
  out_degree  = 0 (no causal descendants)
"""

import os
import threading
import time
from typing import Optional


class MemoryLeakFault:
    """
    Leaks memory at `growth_rate_mb` MB/s in a background thread.
    Uses a list of bytearrays to prevent GC collection.
    """

    def __init__(
        self,
        duration_sec: int = 120,
        growth_rate_mb: float = 10.0,
        **kwargs,
    ):
        self.duration_sec = duration_sec
        self.growth_rate_mb = growth_rate_mb
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # Hold references to prevent GC
        self._allocated_chunks: list = []

    def _leak_loop(self) -> None:
        chunk_size_bytes = int(self.growth_rate_mb * 1024 * 1024)
        interval_sec = 1.0  # allocate one chunk per second

        while not self._stop_event.is_set():
            try:
                chunk = bytearray(chunk_size_bytes)
                # Touch every page to force physical allocation (defeat lazy alloc)
                for i in range(0, len(chunk), 4096):
                    chunk[i] = 0xDE
                self._allocated_chunks.append(chunk)
            except MemoryError:
                # We've hit the limit — keep the references alive, don't crash
                pass
            self._stop_event.wait(timeout=interval_sec)

    def run(self) -> list[int]:
        """Start the leak thread. Returns [pid] of THIS process (the root cause)."""
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._leak_loop, daemon=True, name="mem_leak_worker")
        self._thread.start()
        return [os.getpid()]

    def cleanup(self) -> None:
        """Stop the leak thread and release all allocated memory."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._allocated_chunks.clear()
