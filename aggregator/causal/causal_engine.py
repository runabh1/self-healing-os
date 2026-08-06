"""
Causal Engine — Dual-method consensus engine.

Runs PC algorithm and Granger causality in parallel.
Applies consensus rules to produce a final confidence score per edge.

Consensus Rules:
  ┌─────────────────┬──────────────────┬──────────────┬──────────────────────┐
  │ PC agrees       │ Granger agrees   │ Confidence   │ Action               │
  ├─────────────────┼──────────────────┼──────────────┼──────────────────────┤
  │ Yes             │ Yes              │ 0.70–1.00    │ Auto-remediate        │
  │ Yes             │ No               │ 0.40–0.69    │ Log recommendation   │
  │ No              │ Yes              │ 0.40–0.69    │ Log recommendation   │
  │ No              │ No               │ 0.00–0.39    │ Log uncertainty      │
  └─────────────────┴──────────────────┴──────────────┴──────────────────────┘

The engine builds a combined causal graph from the consensus edges,
annotated with confidence scores. Runs on the anomalous subgraph only
(processes with anomaly_score >= threshold) for efficiency.
"""

from __future__ import annotations

import concurrent.futures
import logging
import time
from collections import defaultdict
from typing import Optional

import numpy as np

from .granger import run_granger
from .pc_algorithm import run_pc_algorithm

logger = logging.getLogger(__name__)

# Confidence thresholds
HIGH_CONFIDENCE = 0.70    # both methods agree → auto-remediate
MED_CONFIDENCE = 0.40     # one method agrees → recommend only
LOW_CONFIDENCE = 0.0      # neither agrees → log uncertainty


@staticmethod
def _edge_key(src: str, dst: str) -> tuple[str, str]:
    return (src, dst)


class CausalEngine:
    """
    Orchestrates dual-method causal discovery and produces consensus edges.
    """

    def __init__(
        self,
        alpha: float = 0.05,
        max_granger_lag: int = 4,
        min_samples: int = 20,
    ):
        self.alpha = alpha
        self.max_granger_lag = max_granger_lag
        self.min_samples = min_samples
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)

    def _build_anomaly_matrix(
        self,
        node_history: dict[str, list[float]],
    ) -> tuple[np.ndarray, list[str]]:
        """
        Convert per-node anomaly score history to a T×N matrix.

        node_history: {node_key: [score_t0, score_t1, ...]}
        Returns: (matrix, ordered_labels)
        """
        if not node_history:
            return np.array([]).reshape(0, 0), []

        labels = list(node_history.keys())
        # Find common length (use min to align)
        min_len = min(len(v) for v in node_history.values())
        if min_len < self.min_samples:
            return np.array([]).reshape(0, 0), []

        matrix = np.array([
            node_history[label][-min_len:]  # take last min_len samples
            for label in labels
        ], dtype=np.float64).T  # shape: (T, N)

        return matrix, labels

    def analyze(
        self,
        node_score_history: dict[str, list[float]],
        graph_edges: Optional[list[dict]] = None,
    ) -> dict:
        """
        Run dual causal analysis on a set of nodes.

        Args:
            node_score_history: {node_key: [anomaly_scores over time]}
            graph_edges:        Optional existing dependency graph edges for
                                constraint-based filtering.

        Returns:
            {
                "consensus_edges": [{src, dst, confidence, pc_agreed, granger_agreed}],
                "pc_result": {...},
                "granger_result": {...},
                "analysis_time_ms": float,
                "n_samples": int,
                "n_variables": int,
            }
        """
        start_t = time.time()

        matrix, labels = self._build_anomaly_matrix(node_score_history)

        if matrix.size == 0:
            return {
                "consensus_edges": [],
                "pc_result": {"error": "insufficient data"},
                "granger_result": {"error": "insufficient data"},
                "analysis_time_ms": 0,
                "n_samples": 0,
                "n_variables": len(labels),
                "message": f"Need ≥ {self.min_samples} samples. Have {len(next(iter(node_score_history.values()), []))}",
            }

        # Run both methods in parallel
        pc_future = self._executor.submit(
            run_pc_algorithm,
            matrix,
            labels,
            self.alpha,
        )
        granger_future = self._executor.submit(
            run_granger,
            matrix,
            labels,
            self.max_granger_lag,
            self.alpha,
        )

        pc_result = pc_future.result()
        granger_result = granger_future.result()

        logger.info(
            f"CausalEngine results: pc_edges={len(pc_result.get('edges',[]))} "
            f"granger_edges={len(granger_result.get('edges',[]))}"
        )

        # Build sets of edges from each method
        pc_edges: set[tuple[str, str]] = set()
        for e in pc_result.get("edges", []):
            if e.get("direction") == "directed":
                pc_edges.add((e["src"], e["dst"]))

        granger_edges: set[tuple[str, str]] = {
            (e["src"], e["dst"])
            for e in granger_result.get("edges", [])
        }

        # Build consensus edge map with p-values from Granger for weights
        granger_weight: dict[tuple, float] = {
            (e["src"], e["dst"]): e.get("weight", 0.5)
            for e in granger_result.get("edges", [])
        }

        all_edges = pc_edges | granger_edges
        consensus_edges = []

        for src, dst in all_edges:
            pc_agreed = (src, dst) in pc_edges
            granger_agreed = (src, dst) in granger_edges

            if pc_agreed and granger_agreed:
                confidence = 0.70 + 0.30 * granger_weight.get((src, dst), 0.5)
                action_level = "auto_remediate"
            elif pc_agreed or granger_agreed:
                confidence = 0.40 + 0.25 * granger_weight.get((src, dst), 0.5)
                action_level = "recommend_only"
            else:
                confidence = 0.10
                action_level = "log_uncertainty"

            consensus_edges.append({
                "src": src,
                "dst": dst,
                "confidence": round(confidence, 3),
                "pc_agreed": pc_agreed,
                "granger_agreed": granger_agreed,
                "action_level": action_level,
                "granger_pvalue": granger_weight.get((src, dst), 1.0),
            })

        # Sort by confidence descending
        consensus_edges.sort(key=lambda x: x["confidence"], reverse=True)

        elapsed_ms = (time.time() - start_t) * 1000
        logger.info(
            f"Causal engine: {len(consensus_edges)} consensus edges "
            f"({len(labels)} nodes, {matrix.shape[0]} samples) in {elapsed_ms:.1f}ms"
        )

        return {
            "consensus_edges": consensus_edges,
            "pc_result": pc_result,
            "granger_result": granger_result,
            "analysis_time_ms": round(elapsed_ms, 1),
            "n_samples": matrix.shape[0],
            "n_variables": len(labels),
            "labels": labels,
        }

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False)
