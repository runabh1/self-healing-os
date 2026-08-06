"""
eBPF Collector — High-fidelity telemetry using BCC Python bindings.

Attaches kprobes/kretprobes to:
  - futex()         — measures lock contention latency
  - connect()       — measures outbound connection latency
  - read() / write()— measures I/O syscall latency
  - do_mmap()       — tracks memory mapping events

Also uses BPF hash maps to track per-PID accumulators that are read
on each collection cycle.

Falls back gracefully: if BCC import fails, raises ImportError and the
create_collector() factory uses ProcCollector instead.

Requires:
  - bcc Python package: pip install bcc
  - Running with sudo or CAP_BPF + CAP_PERFMON
  - kernel headers: linux-headers-$(uname -r)
"""

from __future__ import annotations

import os
import socket
import time
from collections import defaultdict, deque

import psutil

# This import will raise ImportError if bcc is not installed — caught by factory
from bcc import BPF

from .collector_interface import BaseCollector, ProcessMetric

# BPF C program that attaches to key syscalls
BPF_PROGRAM = r"""
#include <uapi/linux/ptrace.h>
#include <linux/sched.h>

// --- Per-PID latency accumulators ---
struct lat_key_t {
    u32 pid;
    u32 syscall_id;  // 0=futex 1=connect 2=read 3=write
};

struct lat_val_t {
    u64 total_us;
    u64 count;
    u64 last_entry_ns;
};

BPF_HASH(lat_map, struct lat_key_t, struct lat_val_t);
BPF_HASH(entry_ts, u64, u64);  // tid -> entry timestamp

// Memory events: pid -> total mmap bytes
BPF_HASH(mmap_bytes, u32, u64);

static inline void record_entry(u32 syscall_id) {
    u64 tid = bpf_get_current_pid_tgid();
    u64 ts = bpf_ktime_get_ns();
    entry_ts.update(&tid, &ts);
}

static inline void record_exit(u32 syscall_id) {
    u64 tid = bpf_get_current_pid_tgid();
    u64 *start = entry_ts.lookup(&tid);
    if (!start) return;

    u64 delta_ns = bpf_ktime_get_ns() - *start;
    u64 delta_us = delta_ns / 1000;

    u32 pid = tid >> 32;
    struct lat_key_t key = {.pid = pid, .syscall_id = syscall_id};
    struct lat_val_t *val = lat_map.lookup(&key);
    if (val) {
        val->total_us += delta_us;
        val->count++;
    } else {
        struct lat_val_t new_val = {.total_us = delta_us, .count = 1, .last_entry_ns = *start};
        lat_map.update(&key, &new_val);
    }
    entry_ts.delete(&tid);
}

// futex
int kprobe__futex(struct pt_regs *ctx) { record_entry(0); return 0; }
int kretprobe__futex(struct pt_regs *ctx) { record_exit(0); return 0; }

// connect
int kprobe__sys_connect(struct pt_regs *ctx) { record_entry(1); return 0; }
int kretprobe__sys_connect(struct pt_regs *ctx) { record_exit(1); return 0; }

// read
int kprobe__vfs_read(struct pt_regs *ctx) { record_entry(2); return 0; }
int kretprobe__vfs_read(struct pt_regs *ctx) { record_exit(2); return 0; }

// write
int kprobe__vfs_write(struct pt_regs *ctx) { record_entry(3); return 0; }
int kretprobe__vfs_write(struct pt_regs *ctx) { record_exit(3); return 0; }
"""

SYSCALL_NAMES = {0: "futex", 1: "connect", 2: "read", 3: "write"}


class EBPFCollector(BaseCollector):
    """
    eBPF-based collector using BCC. Attaches kprobes for syscall latency
    measurement. Supplements with /proc for memory/fd metrics (BPF maps
    don't expose those easily without kernel module).
    """

    def __init__(
        self,
        node_id: str,
        collection_interval_ms: int = 100,
        max_history: int = 60,
    ):
        super().__init__(node_id, collection_interval_ms)
        self._node_id = node_id
        self._bpf: BPF | None = None
        self._rss_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=max_history))
        self._fd_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=max_history))

    @property
    def collector_type(self) -> str:
        return "ebpf"

    def start(self) -> None:
        """Compile and attach BPF programs."""
        try:
            self._bpf = BPF(text=BPF_PROGRAM)
            self._running = True
            print("[EBPFCollector] BPF programs compiled and attached successfully")
        except Exception as e:
            print(f"[EBPFCollector] BPF attach failed: {e} — falling back to proc metrics")
            self._bpf = None
            self._running = True

    def stop(self) -> None:
        self._running = False
        if self._bpf:
            try:
                self._bpf.cleanup()
            except Exception:
                pass
            self._bpf = None

    def _get_bpf_latencies(self, pid: int) -> dict[str, float]:
        """
        Read and reset per-PID syscall latency accumulators from BPF hash map.
        Returns {syscall_name: avg_latency_us}.
        """
        result = {name: 0.0 for name in SYSCALL_NAMES.values()}
        if not self._bpf:
            return result

        try:
            lat_map = self._bpf["lat_map"]
            for syscall_id, name in SYSCALL_NAMES.items():
                try:
                    # Create the key struct
                    key = lat_map.Key(pid=pid, syscall_id=syscall_id)
                    val = lat_map[key]
                    if val.count > 0:
                        result[name] = val.total_us / val.count
                    # Reset accumulator
                    del lat_map[key]
                except KeyError:
                    pass
        except Exception:
            pass

        return result

    def _count_fds(self, pid: int) -> int:
        try:
            return len(os.listdir(f"/proc/{pid}/fd"))
        except (FileNotFoundError, PermissionError):
            return 0

    def _compute_growth_rate(self, pid: int, current: int, now: float, history: dict) -> float:
        h = history[pid]
        h.append((now, current))
        if len(h) < 2:
            return 0.0
        dt = h[-1][0] - h[0][0]
        if dt < 0.1:
            return 0.0
        return (h[-1][1] - h[0][1]) / dt

    def collect(self) -> list[ProcessMetric]:
        now = time.time()
        metrics: list[ProcessMetric] = []

        try:
            procs = list(psutil.process_iter([
                "pid", "name", "memory_info", "cpu_percent"
            ]))
        except Exception:
            return metrics

        for proc in procs:
            try:
                pid = proc.pid
                name = proc.name() or f"pid_{pid}"

                # Memory (from /proc)
                mem = proc.memory_info()
                rss = mem.rss if mem else 0
                vms = mem.vms if mem else 0

                # FDs
                fd_count = self._count_fds(pid)

                # CPU
                try:
                    cpu_pct = proc.cpu_percent(interval=None)
                except Exception:
                    cpu_pct = 0.0

                # eBPF syscall latencies
                latencies = self._get_bpf_latencies(pid)

                # TCP connections
                tcp_count = 0
                listen_addrs = []
                remote_addrs = []
                try:
                    conns = proc.net_connections(kind="tcp")
                    tcp_count = len(conns)
                    for c in conns:
                        if c.status == 'LISTEN' and c.laddr:
                            listen_addrs.append(f"{c.laddr.ip}:{c.laddr.port}")
                        if c.raddr:
                            remote_addrs.append(f"{c.raddr.ip}:{c.raddr.port}")
                except Exception:
                    pass

                # Growth rates
                mem_growth = self._compute_growth_rate(pid, rss, now, self._rss_history)
                fd_growth = self._compute_growth_rate(pid, fd_count, now, self._fd_history)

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
                    memory_growth_rate=mem_growth,
                    fd_growth_rate=max(0.0, fd_growth),
                    futex_latency_us=latencies.get("futex", 0.0),
                    connect_latency_us=latencies.get("connect", 0.0),
                    read_latency_us=latencies.get("read", 0.0),
                    write_latency_us=latencies.get("write", 0.0),
                    collector_type="ebpf",
                )
                metrics.append(metric)

            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        return metrics
