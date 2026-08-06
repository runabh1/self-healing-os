"""
Global Graph Builder — merges per-node local graphs into one global causal graph.

Cross-node edges are added when:
  - The same socket address (ip:port) appears in /proc/net/tcp on both sides
    (one node has it as LOCAL, the other as REMOTE)
  - The anomaly score matrices from both nodes show correlated changes

The global graph is a networkx.DiGraph where nodes are identified by
the composite key: "{node_id}::{pid}" to prevent PID collisions across nodes.

Edge weights carry causal confidence (updated by the causal engine) and
edge type (socket / cgroup / ipc / causal_inferred).

BUG FIX (2026-08-02):
  Added mark_root_cause() / clear_root_cause() so the graph node itself
  carries an `is_root_cause` flag that flows through to_dict() → WS → frontend.
  Previously root_cause_key was only stored on the Incident object, so the
  graph coloring code in graph.js had no way to know which node was purple
  between analysis cycles.
  Also added per-cycle debug logging of node/edge counts.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

import networkx as nx

logger = logging.getLogger(__name__)


def _node_key(node_id: str, pid: int) -> str:
    """Globally unique node key: 'node1::1234'"""
    return f"{node_id}::{pid}"


class GlobalGraphBuilder:
    """
    Maintains the global dependency graph across all nodes.
    Thread-safe for concurrent updates from the poller.
    """

    def __init__(self, max_nodes: int = 200):
        self._graph = nx.DiGraph()
        self._lock = threading.RLock()
        self._last_updated: float = 0.0
        self._max_nodes = max_nodes
        # socket address -> global_node_key, for cross-node edge detection
        # addr format: "ip:port"
        self._tcp_listen_map: dict[str, str] = {}  # addr -> global_key (server side)
        self._current_root_cause: Optional[str] = None
        self._update_cycle: int = 0

    @property
    def graph(self) -> nx.DiGraph:
        return self._graph

    @property
    def last_updated(self) -> float:
        return self._last_updated

    def update_node(self, node_id: str, snapshot: dict) -> None:
        """
        Incorporate a fresh snapshot from one node agent into the global graph.

        snapshot format (from GET /metrics):
        {
            "node_id": str,
            "processes": [{pid, name, anomaly_score, ...}],
            "graph": {"nodes": [...], "edges": [...]},
            "timestamp": float,
        }
        """
        with self._lock:
            processes = snapshot.get("processes", [])
            local_graph = snapshot.get("graph", {})
            ts = snapshot.get("timestamp", time.time())

            # Remove stale nodes from prior snapshots for this node when the
            # incoming payload is smaller than the previous view.
            current_keys = {_node_key(node_id, proc.get("pid")) for proc in processes if proc.get("pid") is not None}
            stale_keys = [
                n for n in self._graph.nodes
                if n.startswith(f"{node_id}::") and n not in current_keys
            ]
            if stale_keys:
                self._graph.remove_nodes_from(stale_keys)

            # --- Update/add process nodes ---
            for proc in processes:
                pid = proc.get("pid")
                if pid is None:
                    continue
                gkey = _node_key(node_id, pid)

                self._graph.add_node(
                    gkey,
                    pid=pid,
                    name=proc.get("name", f"pid_{pid}"),
                    node_id=node_id,
                    anomaly_score=proc.get("anomaly_score", 0.0),
                    is_anomalous=proc.get("is_anomalous", False),
                    rss_bytes=proc.get("rss_bytes", 0),
                    fd_count=proc.get("fd_count", 0),
                    cpu_pct=proc.get("cpu_pct", 0.0),
                    memory_growth_rate=proc.get("memory_growth_rate", 0.0),
                    fd_growth_rate=proc.get("fd_growth_rate", 0.0),
                    futex_latency_us=proc.get("futex_latency_us", 0.0),
                    connect_latency_us=proc.get("connect_latency_us", 0.0),
                    feature_importances=proc.get("feature_importances", {}),
                    timestamp=ts,
                    # Preserve root cause flag if already set
                    is_root_cause=(gkey == self._current_root_cause),
                )

            if self._graph.number_of_nodes() > self._max_nodes:
                self._prune_to_max_nodes()

            # --- Replicate local edges into global graph ---
            local_edges = local_graph.get("edges", [])
            logger.debug(f"[GlobalGraph.update_node] node={node_id} received local_graph edges={len(local_edges)}")
            if local_edges:
                logger.debug(f"[GlobalGraph.update_node] sample_local_edges={local_edges[:8]}")
            for edge in local_edges:
                src_pid = edge.get("src")
                dst_pid = edge.get("dst")
                if src_pid is None or dst_pid is None:
                    continue
                src_key = _node_key(node_id, src_pid)
                dst_key = _node_key(node_id, dst_pid)
                if self._graph.has_node(src_key) and self._graph.has_node(dst_key):
                    self._graph.add_edge(
                        src_key,
                        dst_key,
                        edge_type=edge.get("edge_type", "local"),
                        weight=edge.get("weight", 1.0),
                        causal_weight=edge.get("weight", 1.0),
                        origin="local_graph",
                    )
                    logger.debug(f"[GlobalGraph.update_node] added local edge: {src_key} -> {dst_key} type={edge.get('edge_type')}")


            self._update_cycle += 1
            n_nodes = self._graph.number_of_nodes()
            n_edges = self._graph.number_of_edges()
            n_local_edges = len(local_edges)

            # Debug: log node/edge counts every 10 update cycles
            if self._update_cycle % 10 == 1:
                logger.info(
                    f"[GlobalGraph cycle={self._update_cycle}] "
                    f"node={node_id} processes={len(processes)} "
                    f"local_edges={n_local_edges} "
                    f"global_nodes={n_nodes} global_edges={n_edges} "
                    f"root_cause={self._current_root_cause}"
                )
            elif n_local_edges == 0 and len(processes) > 0:
                logger.debug(
                    f"[GlobalGraph] node={node_id} sent {len(processes)} processes "
                    f"but ZERO local edges — check local_graph.py inode detection"
                )


            self._last_updated = time.time()

    def _prune_to_max_nodes(self) -> None:
        """Trim the graph to a bounded size by removing the least recently updated nodes."""
        if self._graph.number_of_nodes() <= self._max_nodes:
            return

        ordered_nodes = sorted(
            self._graph.nodes(data=True),
            key=lambda item: (item[1].get("timestamp", 0.0), item[0]),
        )
        excess = self._graph.number_of_nodes() - self._max_nodes
        for node, _ in ordered_nodes[:excess]:
            self._graph.remove_node(node)

        if self._current_root_cause and self._graph.has_node(self._current_root_cause):
            self._graph.nodes[self._current_root_cause]["is_root_cause"] = True
        elif self._current_root_cause and not self._graph.has_node(self._current_root_cause):
            self._current_root_cause = None

    def mark_root_cause(self, node_key: str) -> None:
        """
        Mark a node as the identified root cause.
        Sets is_root_cause=True on that node and clears it from all others.
        Called by the analysis loop after the dispatcher identifies the top candidate.
        """
        with self._lock:
            old = self._current_root_cause
            self._current_root_cause = node_key
            # Clear old root cause flag
            if old and old != node_key and self._graph.has_node(old):
                self._graph.nodes[old]["is_root_cause"] = False
            # Set new root cause flag
            if self._graph.has_node(node_key):
                self._graph.nodes[node_key]["is_root_cause"] = True
                logger.info(f"[GlobalGraph] Root cause marked: {node_key}")

    def clear_root_cause(self) -> None:
        """Clear root cause flag from all nodes (called when incident resolves)."""
        with self._lock:
            if self._current_root_cause and self._graph.has_node(self._current_root_cause):
                self._graph.nodes[self._current_root_cause]["is_root_cause"] = False
            self._current_root_cause = None
            logger.info("[GlobalGraph] Root cause cleared.")

    def set_node_predicted_risk(self, node_key: str, value: bool) -> None:
        """Set the predicted_risk flag on a graph node.

        Called by the early-warning system in the analysis loop when a node's
        anomaly score slope predicts it will cross the threshold before it does.
        Setting value=True gives the frontend a distinct state (orange/amber)
        that is visually distinct from both Normal and Anomalous.
        """
        with self._lock:
            if self._graph.has_node(node_key):
                self._graph.nodes[node_key]["predicted_risk"] = value
                if value:
                    logger.info(f"[GlobalGraph] Node {node_key} flagged as PREDICTED_RISK")

    def add_cross_node_edge(
        self,
        src_node_id: str, src_pid: int,
        dst_node_id: str, dst_pid: int,
        edge_type: str = "cross_node_socket",
        weight: float = 1.0,
    ) -> None:
        """Manually add a cross-node edge (e.g. when network partition is detected)."""
        with self._lock:
            src_key = _node_key(src_node_id, src_pid)
            dst_key = _node_key(dst_node_id, dst_pid)
            if self._graph.has_node(src_key) and self._graph.has_node(dst_key):
                self._graph.add_edge(
                    src_key, dst_key,
                    edge_type=edge_type,
                    weight=weight,
                    causal_weight=weight,
                        origin="cross_node",
                )

    def detect_cross_node_edges(self, all_snapshots: dict[str, dict]) -> int:
        """
        Scan TCP connection info across all nodes to find cross-node socket pairs.
        A cross-node edge exists when:
          - Node A has a process with LOCAL addr X:p listening
          - Node B has a process with REMOTE addr X:p connected

        Returns: number of cross-node edges added.
        """
        # Build map: listen_addr -> (node_id, pid)
        listen_map: dict[str, tuple[str, int]] = {}
        connect_pairs: list[tuple[str, int, str]] = []  # (node_id, pid, remote_addr)

        for node_id, snapshot in all_snapshots.items():
            for proc in snapshot.get("processes", []):
                pid = proc.get("pid")
                # TCP info would be in extended metrics — for now use connected_pids
                # In a real deployment, /proc/net/tcp is parsed by the collector

        # TODO: For full cross-node detection, node agent should expose
        # /proc/net/tcp entries in the /metrics response.
        # Placeholder: return 0 for now.
        return 0

    def add_causal_edges(self, consensus_edges: list[dict]) -> int:
        """
        Add inferred causal consensus edges to the global graph.
        Existing local edges are upgraded to causal_inferred when evidence exists.
        """
        added = 0
        with self._lock:
            for edge in consensus_edges:
                src_key = edge.get("src")
                dst_key = edge.get("dst")
                confidence = float(edge.get("confidence", 0.0))
                if src_key is None or dst_key is None:
                    continue
                if not self._graph.has_node(src_key) or not self._graph.has_node(dst_key):
                    continue
                if self._graph.has_edge(src_key, dst_key):
                    data = self._graph.edges[src_key, dst_key]
                    data["edge_type"] = "causal_inferred"
                    data["origin"] = "causal_consensus"
                    data["causal_weight"] = max(data.get("causal_weight", 0.0), confidence)
                    data["confidence"] = confidence
                else:
                    self._graph.add_edge(
                        src_key,
                        dst_key,
                        edge_type="causal_inferred",
                        weight=confidence,
                        causal_weight=confidence,
                        origin="causal_consensus",
                        confidence=confidence,
                    )
                    added += 1
        if added > 0:
            logger.info(f"[GlobalGraph] {added} causal edges added from consensus.")
        return added

    def decay_edge_weight(self, src_key: str, dst_key: str, decay: float = 0.9) -> None:
        """
        Apply exponential weight decay to a causal edge.
        Called by the counterfactual validator when a diagnosis was wrong.
        """
        with self._lock:
            if self._graph.has_edge(src_key, dst_key):
                current = self._graph.edges[src_key, dst_key].get("causal_weight", 1.0)
                new_weight = current * decay
                self._graph.edges[src_key, dst_key]["causal_weight"] = new_weight
                logger.info(
                    f"Edge weight decayed: {src_key} → {dst_key}: "
                    f"{current:.3f} → {new_weight:.3f}"
                )

    def reinforce_edge_weight(self, src_key: str, dst_key: str, increment: float = 0.05) -> None:
        """
        Slightly increase edge weight when a causal diagnosis is validated.
        Weight is capped at 1.0.
        """
        with self._lock:
            if self._graph.has_edge(src_key, dst_key):
                current = self._graph.edges[src_key, dst_key].get("causal_weight", 1.0)
                new_weight = min(1.0, current + increment)
                self._graph.edges[src_key, dst_key]["causal_weight"] = new_weight

    def get_anomalous_subgraph(self, score_threshold: float = 0.5) -> nx.DiGraph:
        """
        Return the subgraph of currently anomalous nodes and their neighbors.
        Used by the causal engine to focus analysis.
        """
        with self._lock:
            anomalous = [
                n for n, d in self._graph.nodes(data=True)
                if d.get("anomaly_score", 0.0) >= score_threshold
            ]
            # Include direct neighbors
            neighbors = set(anomalous)
            for n in anomalous:
                neighbors.update(self._graph.predecessors(n))
                neighbors.update(self._graph.successors(n))

            return self._graph.subgraph(neighbors).copy()

    def to_dict(self, max_nodes: int = 60) -> dict:
        """Serialize global graph to compact JSON for the dashboard.

        Strategy: prioritise anomalous nodes + their 1-hop neighbours,
        cap at max_nodes to keep the payload small (avoids 4 MB blobs
        that freeze the browser when every cgroup_colocation edge is
        included in a 300-node graph).

        Only causal_inferred and cross_node edges are emitted; local
        cgroup_colocation edges are stripped — the frontend only cares
        about causal structure, not the raw cgroup membership graph.
        """
        with self._lock:
            n_nodes_total = self._graph.number_of_nodes()
            n_edges_total = self._graph.number_of_edges()

            # --- Step 1: pick which nodes to include ---
            all_nodes = list(self._graph.nodes(data=True))

            # Sort: root-cause first, then by descending anomaly score
            def sort_key(item):
                key, data = item
                rc_bonus = 2.0 if key == self._current_root_cause else 0.0
                return -(data.get("anomaly_score", 0.0) + rc_bonus)

            sorted_nodes = sorted(all_nodes, key=sort_key)

            # Always include root cause if present
            seed_keys: set[str] = set()
            if self._current_root_cause and self._graph.has_node(self._current_root_cause):
                seed_keys.add(self._current_root_cause)

            # Add anomalous nodes
            for key, data in sorted_nodes:
                if data.get("anomaly_score", 0.0) >= 0.4:
                    seed_keys.add(key)

            # Add 1-hop neighbours of anomalous nodes
            neighbours: set[str] = set()
            for key in list(seed_keys):
                neighbours.update(self._graph.predecessors(key))
                neighbours.update(self._graph.successors(key))
            seed_keys.update(neighbours)

            # If still too small, pad with highest-scoring nodes
            if len(seed_keys) < 10:
                for key, _ in sorted_nodes:
                    seed_keys.add(key)
                    if len(seed_keys) >= 30:
                        break

            # Cap at max_nodes, keeping seed order (highest anomaly first)
            ordered_keys = [
                key for key, _ in sorted_nodes if key in seed_keys
            ][:max_nodes]
            key_set = set(ordered_keys)

            # --- Step 2: serialise nodes ---
            nodes_out = []
            for key in ordered_keys:
                data = self._graph.nodes[key]
                nodes_out.append({
                    "id": key,
                    **{
                        k: v for k, v in data.items()
                        if isinstance(v, (str, int, float, bool, dict, list))
                    },
                    "is_root_cause": data.get("is_root_cause", False),
                    "predicted_risk": data.get("predicted_risk", False),
                })

            # --- Step 3: serialise edges (skip cgroup_colocation) ---
            SKIP_EDGE_TYPES = {"cgroup_colocation", "local"}
            edges_out = []
            for u, v, data in self._graph.edges(data=True):
                if u not in key_set or v not in key_set:
                    continue
                etype = data.get("edge_type", "")
                if etype in SKIP_EDGE_TYPES:
                    continue
                edges_out.append({
                    "source": u,
                    "target": v,
                    **{k: val for k, val in data.items()
                       if isinstance(val, (str, int, float, bool))
                       and k not in ("source", "target")},
                })

            return {
                "nodes": nodes_out,
                "edges": edges_out,
                "node_count": n_nodes_total,
                "edge_count": n_edges_total,
                "visible_nodes": len(nodes_out),
                "visible_edges": len(edges_out),
                "last_updated": self._last_updated,
                "root_cause_node": self._current_root_cause,
            }
