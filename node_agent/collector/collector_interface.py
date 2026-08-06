"""
Collector Interface — Abstract base class and auto-detection logic.

Auto-detects whether eBPF (bpftrace/bcc) is available.
If yes: returns EBPFCollector.
If no (or import fails): returns ProcCollector.

Both share the same ProcessMetric dataclass so downstream code is collector-agnostic.
"""

from __future__ import annotations

import os
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class ProcessMetric:
    """
    A single measurement snapshot for one process at one point in time.
    All time fields are in microseconds unless noted.
    """
    # Identity
    pid: int
    name: str
    node_id: str          # hostname of the node agent
    timestamp: float      # Unix timestamp (seconds)

    # Memory
    rss_bytes: int = 0    # Resident Set Size (physical RAM used)
    vms_bytes: int = 0    # Virtual Memory Size

    # File descriptors
    fd_count: int = 0

    # CPU
    cpu_pct: float = 0.0
    runqueue_delay_us: float = 0.0  # Time spent waiting in run queue

    # Syscall latencies (microseconds, rolling average over collection window)
    futex_latency_us: float = 0.0
    connect_latency_us: float = 0.0
    read_latency_us: float = 0.0
    write_latency_us: float = 0.0

    # Network
    tcp_connections: int = 0
    tcp_listen_addrs: list[str] = field(default_factory=list)
    tcp_remote_addrs: list[str] = field(default_factory=list)
    tcp_retransmits: int = 0
    net_errors: int = 0

    # Derived / computed
    memory_growth_rate: float = 0.0   # bytes/sec (computed over rolling window)
    fd_growth_rate: float = 0.0       # fds/sec

    # Graph edges: list of PIDs this process has open fd connections to
    connected_pids: list[int] = field(default_factory=list)

    # Set by scorer
    anomaly_score: float = 0.0        # [0, 1] — 0=normal, 1=highly anomalous
    is_anomalous: bool = False

    # Source
    collector_type: str = "proc"      # "ebpf" or "proc"


class BaseCollector(ABC):
    """Abstract base for eBPF and proc collectors."""

    def __init__(self, node_id: str, collection_interval_ms: int = 100):
        self.node_id = node_id
        self.collection_interval_ms = collection_interval_ms
        self._running = False

    @abstractmethod
    def collect(self) -> list[ProcessMetric]:
        """
        Collect current metrics for all visible processes.
        Returns a list of ProcessMetric (one per process).
        """

    @abstractmethod
    def start(self) -> None:
        """Initialize collector resources (attach probes, open /proc handles, etc.)"""

    @abstractmethod
    def stop(self) -> None:
        """Release resources."""

    @property
    @abstractmethod
    def collector_type(self) -> str:
        """'ebpf' or 'proc'"""


def _ebpf_available() -> bool:
    """
    Check if bpftrace or bcc Python bindings are available.
    Runs a trivial bpftrace probe as a quick smoke test.
    """
    # Check for bcc Python module first (used by EBPFCollector)
    try:
        import bcc  # noqa: F401
        return True
    except ImportError:
        pass

    # Check for bpftrace binary as fallback indicator
    try:
        result = subprocess.run(
            ["sudo", "bpftrace", "-e", "BEGIN { printf(\"bpf ok\\n\"); exit(); }"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.returncode == 0 and "bpf ok" in result.stdout
    except (FileNotFoundError, subprocess.TimeoutExpired, PermissionError):
        return False


def create_collector(
    node_id: str,
    collection_interval_ms: int = 100,
    force_proc: bool = False,
    tracked_services: Optional[list[str]] = None,
) -> BaseCollector:
    """
    Factory function: returns the best available collector.

    Args:
        node_id:               Hostname / identifier for this node.
        collection_interval_ms: Polling interval.
        force_proc:            If True, always use ProcCollector (useful for testing).
        tracked_services:      Optional allowlist of process names to monitor.
                               Empty/None = monitor all processes.
    """
    if not force_proc and _ebpf_available():
        from .ebpf_collector import EBPFCollector
        print(f"[Collector] eBPF available — using EBPFCollector for node '{node_id}'")
        return EBPFCollector(node_id=node_id, collection_interval_ms=collection_interval_ms)
    else:
        from .proc_collector import ProcCollector
        print(
            f"[Collector] eBPF unavailable — using ProcCollector (fallback) for node '{node_id}' "
            f"(tracked_services={tracked_services or 'ALL'})"
        )
        return ProcCollector(
            node_id=node_id,
            collection_interval_ms=collection_interval_ms,
            tracked_services=tracked_services or [],
        )
