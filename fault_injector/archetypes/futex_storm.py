"""
Archetype 2: Futex/Deadlock Storm

Simulates a lock-contention cascade: the parent process holds a lock for
a long time, causing N worker threads to spin-wait. This manifests as:
  - High futex syscall latency on all threads
  - CPU run-queue delay spikes (threads blocked in D state)
  - Inter-process relationship: parent PID -> child PIDs via shared socket

Ground Truth:
  root_cause  = THIS process (the lock holder / parent)
  victims     = child worker threads (blocked on the lock)
  cascade_delay = 2-5s (threads queue up quickly)
  out_degree  = N_workers
"""

import os
import socket
import threading
import time
from typing import Optional


class FutexStormFault:
    """
    Creates a futex contention storm:
    1. Parent thread holds a Lock for `hold_ms` milliseconds at a time
    2. N workers all try to acquire the same lock — most spin in futex_wait
    3. A Unix domain socket pair simulates inter-process communication so
       eBPF traces show a socket-based dependency (parent -> children)
    """

    def __init__(
        self,
        duration_sec: int = 60,
        workers: int = 4,
        hold_ms: float = 500.0,
        **kwargs,
    ):
        self.duration_sec = duration_sec
        self.workers = workers
        self.hold_ms = hold_ms
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._sockets: list[socket.socket] = []
        # Shared counters visible in /proc/<pid>/status
        self._contention_count = 0

    def _lock_holder(self) -> None:
        """Parent: acquires lock for hold_ms, releases briefly, repeats."""
        while not self._stop_event.is_set():
            with self._lock:
                # Simulate critical section work
                time.sleep(self.hold_ms / 1000.0)
            # Brief yield to let workers try
            time.sleep(0.001)

    def _worker(self, worker_id: int, sock: socket.socket) -> None:
        """Child: spin-acquires the lock, does tiny work, releases."""
        while not self._stop_event.is_set():
            # This will block in futex_wait while lock_holder holds the lock
            with self._lock:
                self._contention_count += 1
                # Tiny work inside critical section
                _ = sum(range(100))
                # Signal parent via socket (creates the socket dependency edge)
                try:
                    sock.send(b"\x01")
                except (OSError, BrokenPipeError):
                    pass
            time.sleep(0.001)

    def run(self) -> list[int]:
        """
        Start the futex storm.
        Returns [pid] — all threads share the process PID on Linux.
        The causal graph will show THIS PID -> child thread IDs via /proc/tid.
        """
        self._stop_event.clear()

        # Create socket pairs for each worker (simulates IPC dependency)
        for i in range(self.workers):
            parent_sock, child_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            parent_sock.setblocking(False)
            child_sock.setblocking(False)
            self._sockets.extend([parent_sock, child_sock])

            worker_thread = threading.Thread(
                target=self._worker,
                args=(i, child_sock),
                daemon=True,
                name=f"futex_storm_child_{i}",
            )
            self._threads.append(worker_thread)

        # Start lock holder first
        holder_thread = threading.Thread(
            target=self._lock_holder,
            daemon=True,
            name="futex_storm_parent",
        )
        self._threads.insert(0, holder_thread)

        for t in self._threads:
            t.start()

        return [os.getpid()]

    def cleanup(self) -> None:
        self._stop_event.set()
        for t in self._threads:
            t.join(timeout=3)
        for s in self._sockets:
            try:
                s.close()
            except Exception:
                pass
        self._threads.clear()
        self._sockets.clear()
