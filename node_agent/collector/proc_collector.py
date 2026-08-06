"""
Proc Collector — Fallback telemetry collector using /proc filesystem.

Reads per-process metrics from:
  /proc/<pid>/status    — VmRSS, VmSize, Threads, FDSize
  /proc/<pid>/fd/       — actual fd count (symlink count)
  /proc/<pid>/stat      — CPU time, run-queue delays
  /proc/<pid>/net/tcp   — open TCP connections (if accessible)
  /proc/net/tcp         — global TCP table for connection mapping

Polling interval: 10–50ms (configurable via collection_interval_ms).

Configuration:
  tracked_services (list[str]): If non-empty, only collect metrics for
      processes whose name exactly matches one of the listed names.
      Set to [] (empty) to monitor ALL processes on the system.
      Example: ["sshd", "nginx", "python3", "systemd-resolved"]
"""

from __future__ import annotations

import logging
import os
import re
import socket
import struct
import time
from collections import defaultdict, deque
from typing import Optional

import psutil

from .collector_interface import BaseCollector, ProcessMetric

logger = logging.getLogger(__name__)

_startup_logged = False  # log distinct process names once at startup


class ProcCollector(BaseCollector):
    """
    Pure /proc-based collector. No kernel privileges required beyond
    being able to read /proc/<pid>/ for the processes we monitor.
    """

    def __init__(
        self,
        node_id: str,
        collection_interval_ms: int = 100,
        max_history: int = 60,   # keep 60 seconds of history for rate calc
        tracked_services: Optional[list[str]] = None,
    ):
        super().__init__(node_id, collection_interval_ms)
        self._node_id = node_id
        self._max_history = max_history
        # If non-empty, only collect metrics for these process names
        self._tracked_services: Optional[set[str]] = (
            set(tracked_services) if tracked_services else None
        )
        # pid -> deque of (timestamp, rss_bytes) for growth rate calculation
        self._rss_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=max_history))
        self._fd_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=max_history))
        # pid -> last cpu times for delta computation
        self._cpu_times: dict[int, tuple] = {}
        self._last_collect_time: float = 0.0
        self._collect_count: int = 0

    @property
    def collector_type(self) -> str:
        return "proc"

    def start(self) -> None:
        self._running = True
        self._last_collect_time = time.time()
        if self._tracked_services:
            logger.info(
                f"ProcCollector started (node={self._node_id}): "
                f"FILTERED to services: {sorted(self._tracked_services)}"
            )
        else:
            logger.info(
                f"ProcCollector started (node={self._node_id}): "
                f"monitoring ALL processes (set tracked_services in config to filter)"
            )

    def stop(self) -> None:
        self._running = False

    def _read_proc_status(self, pid: int) -> dict[str, str]:
        """Parse /proc/<pid>/status into a dict."""
        result = {}
        try:
            with open(f"/proc/{pid}/status") as f:
                for line in f:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        result[k.strip()] = v.strip()
        except (FileNotFoundError, PermissionError):
            pass
        return result

    def _count_fds(self, pid: int) -> int:
        """Count open file descriptors by listing /proc/<pid>/fd/."""
        try:
            return len(os.listdir(f"/proc/{pid}/fd"))
        except (FileNotFoundError, PermissionError):
            return 0

    def _get_cpu_pct(self, pid: int, proc: psutil.Process) -> float:
        """Get CPU percentage (0-100) for the process."""
        try:
            return proc.cpu_percent(interval=None)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return 0.0

    def _get_tcp_connections(self, pid: int, proc: psutil.Process) -> tuple[int, list[int], list[str], list[str]]:
        """
        Get TCP connection count, connected PIDs, listening addresses, and remote addresses.
        Returns (connection_count, [connected_pids], [listen_addrs], [remote_addrs]).
        """
        try:
            conns = proc.net_connections(kind="tcp")
            count = len(conns)
            connected_pids = self._find_connected_pids(pid, conns)
            listen_addrs = []
            remote_addrs = []
            for c in conns:
                if c.status == 'LISTEN' and c.laddr:
                    listen_addrs.append(f"{c.laddr.ip}:{c.laddr.port}")
                if c.raddr:
                    remote_addrs.append(f"{c.raddr.ip}:{c.raddr.port}")
            return count, connected_pids, listen_addrs, remote_addrs
        except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError):
            return 0, [], [], []

    def _find_connected_pids(self, my_pid: int, my_conns) -> list[int]:
        """
        Cross-reference our connections against all other processes
        to find who we're connected to. This builds the dependency graph.
        """
        if not my_conns:
            return []

        # Build set of our remote (ip, port) addresses
        my_remote = set()
        for c in my_conns:
            if c.raddr:
                my_remote.add((c.raddr.ip, c.raddr.port))

        connected = []
        try:
            for proc in psutil.process_iter(["pid"]):
                if proc.pid == my_pid:
                    continue
                try:
                    other_conns = proc.net_connections(kind="tcp")
                    for c in other_conns:
                        if c.laddr and (c.laddr.ip, c.laddr.port) in my_remote:
                            connected.append(proc.pid)
                            break
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        except Exception:
            pass
        return connected

    def _compute_growth_rate(self, pid: int, current_rss: int, now: float) -> float:
        """Compute bytes/sec growth rate from recent history."""
        history = self._rss_history[pid]
        history.append((now, current_rss))
        if len(history) < 2:
            return 0.0
        oldest_time, oldest_rss = history[0]
        time_delta = now - oldest_time
        if time_delta < 0.1:
            return 0.0
        return (current_rss - oldest_rss) / time_delta

    def _compute_fd_rate(self, pid: int, current_fds: int, now: float) -> float:
        """Compute fd/sec growth rate."""
        history = self._fd_history[pid]
        history.append((now, current_fds))
        if len(history) < 2:
            return 0.0
        oldest_time, oldest_fds = history[0]
        time_delta = now - oldest_time
        if time_delta < 0.1:
            return 0.0
        return max(0.0, (current_fds - oldest_fds) / time_delta)

    def collect(self) -> list[ProcessMetric]:
        """Collect metrics for all running processes (or tracked_services subset)."""
        global _startup_logged

        now = time.time()
        self._collect_count += 1
        metrics: list[ProcessMetric] = []

        try:
            procs = list(psutil.process_iter([
                "pid", "name", "memory_info", "cpu_percent",
                "status", "create_time"
            ]))
        except Exception:
            return metrics

        # Log distinct process names on first cycle (FIX 2 verification aid)
        if not _startup_logged:
            _startup_logged = True
            distinct_names = sorted(set(
                p.name() for p in procs if p.name()
            ))
            logger.info(
                f"[FIX2-VERIFY] Distinct process names visible to collector "
                f"({len(distinct_names)} total): {distinct_names}"
            )
            if self._tracked_services:
                matched = [n for n in distinct_names if n in self._tracked_services]
                logger.info(
                    f"[FIX2-VERIFY] Of those, {len(matched)} match tracked_services "
                    f"filter: {matched}"
                )

        # Log every 60 cycles (≈1 minute) how many distinct names are currently tracked
        if self._collect_count % 60 == 1:
            current_names = sorted(set(
                p.name() for p in procs if p.name()
            ))
            tracked_names = current_names if not self._tracked_services else [
                n for n in current_names if n in self._tracked_services
            ]
            logger.info(
                f"[ProcCollector cycle={self._collect_count}] "
                f"total_procs={len(procs)} distinct_names={len(current_names)} "
                f"tracked_distinct={len(set(tracked_names))} "
                f"tracked_procs={len([p for p in procs if not self._tracked_services or p.name() in self._tracked_services])}"
            )

        for proc in procs:
            try:
                pid = proc.pid
                name = proc.name() or f"pid_{pid}"

                # Apply service filter if configured
                if self._tracked_services and name not in self._tracked_services:
                    continue

                # Memory
                mem = proc.memory_info()
                rss = mem.rss if mem else 0
                vms = mem.vms if mem else 0

                # FDs
                fd_count = self._count_fds(pid)

                # CPU
                cpu_pct = self._get_cpu_pct(pid, proc)

                # TCP
                tcp_count, connected_pids, listen_addrs, remote_addrs = self._get_tcp_connections(pid, proc)

                # Derived rates
                memory_growth = self._compute_growth_rate(pid, rss, now)
                fd_growth = self._compute_fd_rate(pid, fd_count, now)

                metric = ProcessMetric(
                    pid=pid,
                    name=name,
                    node_id=self._node_id,
                    timestamp=now,
                    rss_bytes=rss,
                    vms_bytes=vms,
                    fd_count=fd_count,
                    cpu_pct=cpu_pct,
                    tcp_connections=tcp_count,
                    tcp_listen_addrs=listen_addrs,
                    tcp_remote_addrs=remote_addrs,
                    memory_growth_rate=memory_growth,
                    fd_growth_rate=fd_growth,
                    connected_pids=connected_pids,
                    collector_type="proc",
                )
                metrics.append(metric)

            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        self._last_collect_time = now
        return metrics
