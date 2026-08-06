"""
Local Dependency Graph Builder

Constructs a per-node directed dependency graph using:
  1. /proc/<pid>/fd symlinks — shared sockets between processes
  2. cgroup membership — processes in the same cgroup are co-located
  3. eBPF socket traces (from ProcessMetric.connected_pids) — live IPC edges

The graph is a networkx.DiGraph where:
  - Nodes: process PIDs (with metadata: name, anomaly_score)
  - Edges: directed dependency arrows (A→B means A is connected to / depends on B)

Updated on every collection cycle. Serializable to dict for the aggregator.

BUG FIX (2026-08-02):
  Previously _socket_inode_map was dict[str, int] — one PID per inode.
  When two processes share the same socket inode the second PID overwrote the
  first, so the second-pass edge lookup always found pid_b == pid_a and
  skipped.  Fixed to dict[str, list[int]] so ALL sharers are recorded.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Optional

import networkx as nx

from collector.collector_interface import ProcessMetric

logger = logging.getLogger(__name__)


def _read_cgroup_v2(pid: int) -> str:
    """Read cgroup v2 path for a PID."""
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            line = f.readline().strip()
            # Format: 0::<cgroup_path>
            parts = line.split(":", 2)
            return parts[2] if len(parts) == 3 else ""
    except (FileNotFoundError, PermissionError, IndexError):
        return ""


def _get_socket_inodes(pid: int) -> set[str]:
    """
    List socket inodes open by a process via /proc/<pid>/fd symlinks.
    Symlinks look like: socket:[12345]
    Returns set of inode strings.
    """
    inodes = set()
    try:
        fd_dir = f"/proc/{pid}/fd"
        logger.debug(f"[LocalGraph._get_socket_inodes] pid={pid} listing {fd_dir}")
        for fd_name in os.listdir(fd_dir):
            try:
                target_path = f"{fd_dir}/{fd_name}"
                target = os.readlink(target_path)
                logger.debug(f"[LocalGraph._get_socket_inodes] pid={pid} fd={fd_name} -> {target}")
                m = re.match(r"socket:\[(\d+)\]", target)
                if m:
                    inode = m.group(1)
                    inodes.add(inode)
                    logger.debug(f"[LocalGraph._get_socket_inodes] pid={pid} found socket inode={inode} (fd={fd_name})")
            except (OSError, PermissionError) as e:
                logger.debug(f"[LocalGraph._get_socket_inodes] pid={pid} fd={fd_name} readlink error: {e}")
    except (FileNotFoundError, PermissionError):
        pass
    return inodes


class LocalGraphBuilder:
    """
    Maintains a live directed dependency graph for a single node.
    """

    def __init__(self, node_id: str):
        self.node_id = node_id
        self._graph = nx.DiGraph()
        # FIX: was dict[str, int] — now dict[str, list[int]] to correctly
        # track ALL processes sharing a given socket inode.
        self._socket_inode_map: dict[str, list[int]] = {}
        self._cycle = 0
        self._lock = threading.RLock()

    @property
    def graph(self) -> nx.DiGraph:
        return self._graph

    def update(self, metrics: list[ProcessMetric]) -> nx.DiGraph:
        """
        Rebuild the local graph from the current metric snapshot.
        Called on every collection cycle.
        """
        graph = nx.DiGraph()
        with self._lock:
            self._cycle += 1
            cycle = self._cycle

        # First pass: add all nodes + build inode→[pid, ...] map
        pid_to_inodes: dict[int, set[str]] = {}
        # FIX: store list of PIDs per inode, not just one
        inode_to_pids: dict[str, list[int]] = {}

        for m in metrics:
            graph.add_node(
                m.pid,
                name=m.name,
                node_id=self.node_id,
                anomaly_score=m.anomaly_score,
                is_anomalous=m.is_anomalous,
                rss_bytes=m.rss_bytes,
                fd_count=m.fd_count,
                cpu_pct=m.cpu_pct,
                memory_growth_rate=m.memory_growth_rate,
                fd_growth_rate=m.fd_growth_rate,
                futex_latency_us=m.futex_latency_us,
                connect_latency_us=m.connect_latency_us,
                timestamp=m.timestamp,
            )
            inodes = _get_socket_inodes(m.pid)
            pid_to_inodes[m.pid] = inodes
            logger.debug(f"[LocalGraph.update] pid={m.pid} socket_inodes={inodes}")
            for inode in inodes:
                # Append this PID to the list for this inode
                inode_to_pids.setdefault(inode, []).append(m.pid)
                logger.debug(f"[LocalGraph.update] inode_map: inode={inode} -> pids={inode_to_pids[inode]}")

        # Second pass: add edges for every pair of processes sharing a socket inode
        socket_edges_added = 0
        logger.debug(f"[LocalGraph.update] Building socket edges: pid_to_inodes={pid_to_inodes} inode_to_pids={inode_to_pids}")
        for pid_a, inodes_a in pid_to_inodes.items():
            for inode in inodes_a:
                sharers = inode_to_pids.get(inode, [])
                for pid_b in sharers:
                    logger.debug(f"[LocalGraph.update] considering socket pair: pid_a={pid_a} pid_b={pid_b} inode={inode}")
                    if pid_b != pid_a and graph.has_node(pid_b):
                        if not graph.has_edge(pid_a, pid_b):
                            graph.add_edge(
                                pid_a,
                                pid_b,
                                edge_type="shared_socket",
                                inode=inode,
                                weight=1.0,
                            )
                            socket_edges_added += 1
                            logger.info(f"[LocalGraph.update] added shared_socket edge: {pid_a} -> {pid_b} (inode={inode})")

        # Third pass: add edges from eBPF-traced connected_pids
        ipc_edges_added = 0
        for m in metrics:
            for connected_pid in m.connected_pids:
                if graph.has_node(connected_pid) and connected_pid != m.pid:
                    if not graph.has_edge(m.pid, connected_pid):
                        graph.add_edge(
                            m.pid,
                            connected_pid,
                            edge_type="ipc_traced",
                            weight=1.0,
                        )
                        ipc_edges_added += 1

        # Fourth pass: cgroup co-location edges (weak edges, lower weight)
        pid_to_cgroup: dict[int, str] = {}
        for m in metrics:
            cg = _read_cgroup_v2(m.pid)
            if cg:
                pid_to_cgroup[m.pid] = cg

        cgroup_to_pids: dict[str, list[int]] = {}
        for pid, cg in pid_to_cgroup.items():
            cgroup_to_pids.setdefault(cg, []).append(pid)

        cgroup_edges_added = 0
        for cg, pids in cgroup_to_pids.items():
            if len(pids) > 1:
                for i, pid_a in enumerate(pids):
                    for pid_b in pids[i + 1:]:
                        # Bidirectional weak edges for cgroup co-location
                        for src, dst in [(pid_a, pid_b), (pid_b, pid_a)]:
                            if not graph.has_edge(src, dst):
                                graph.add_edge(
                                    src, dst,
                                    edge_type="cgroup_colocation",
                                    cgroup=cg,
                                    weight=0.3,
                                )
                                cgroup_edges_added += 1

        n_nodes = graph.number_of_nodes()
        n_edges = graph.number_of_edges()

        # Log every 10 cycles so we can diagnose edge issues without flooding logs
        if cycle % 10 == 1:
            logger.info(
                f"[LocalGraph cycle={cycle}] nodes={n_nodes} edges={n_edges} "
                f"(socket={socket_edges_added} ipc={ipc_edges_added} cgroup={cgroup_edges_added})"
            )
        elif n_edges == 0 and n_nodes > 0:
            # Always warn when we have nodes but no edges
            logger.warning(
                f"[LocalGraph cycle={cycle}] {n_nodes} nodes but ZERO edges. "
                "Check /proc/<pid>/fd access permissions and cgroup paths."
            )

        with self._lock:
            self._graph = graph
            return self._graph

    def to_dict(self) -> dict:
        """Serialize graph to a JSON-serializable dict (for /metrics endpoint)."""
        with self._lock:
            nodes = [
                {"pid": n, **data}
                for n, data in self._graph.nodes(data=True)
            ]
            edges = [
                {"src": u, "dst": v, **data}
                for u, v, data in self._graph.edges(data=True)
            ]
            n_nodes = self._graph.number_of_nodes()

        if len(edges) == 0 and n_nodes > 0:
            logger.debug(
                f"[LocalGraph] to_dict() called with 0 edges "
                f"({n_nodes} nodes)"
            )
        return {
            "node_id": self.node_id,
            "nodes": nodes,
            "edges": edges,
            "timestamp": time.time(),
        }
