"""
PC Algorithm Wrapper — Structural causal discovery from time-series anomaly scores.

Uses `causal-learn` (causallearn) PC algorithm with the Fisher-Z conditional
independence test (appropriate for continuous data).

Input:  T×N matrix of anomaly scores (T timesteps, N processes)
Output: Adjacency matrix and directed edges (where direction can be inferred)

The PC algorithm discovers the causal skeleton (which variables are causally
related) and, where Markov conditions allow, the direction of edges.

References:
  - causal-learn: https://causal-learn.readthedocs.io
  - Spirtes et al. (2000) "Causation, Prediction, and Search"
"""

from __future__ import annotations

import logging
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)

CAUSALLEARN_AVAILABLE: Optional[bool] = None
_pc = None
_fisherz = None


def _load_causallearn() -> bool:
    """Load causal-learn only when PC is actually invoked."""
    global CAUSALLEARN_AVAILABLE, _pc, _fisherz
    if CAUSALLEARN_AVAILABLE is not None:
        return CAUSALLEARN_AVAILABLE
    try:
        from causallearn.search.ConstraintBased.PC import pc
        from causallearn.utils.cit import fisherz
    except ImportError:
        CAUSALLEARN_AVAILABLE = False
        logger.warning(
            "causal-learn not installed. PC algorithm unavailable. "
            "Install with: pip install causal-learn"
        )
        return False
    _pc = pc
    _fisherz = fisherz
    CAUSALLEARN_AVAILABLE = True
    return True


def run_pc_algorithm(
    anomaly_matrix: np.ndarray,
    node_labels: list[str],
    alpha: float = 0.05,
    max_cond_set: Optional[int] = None,
) -> dict:
    """
    Run the PC algorithm on a time-series matrix of anomaly scores.

    Args:
        anomaly_matrix: Shape (T, N) — T time steps, N processes.
                        Values should be anomaly scores in [0, 1].
        node_labels:    List of N process identifiers (node_keys).
        alpha:          Significance level for independence tests. Default 0.05.
        max_cond_set:   Maximum conditioning set size (limits compute). None = unlimited.

    Returns:
        {
            "edges": [(src_label, dst_label, direction), ...],
            "adjacency": [[...]] NxN binary matrix,
            "method": "pc_algorithm",
            "n_samples": T,
            "n_variables": N,
            "available": bool,
        }
    """
    result = {
        "edges": [],
        "adjacency": [],
        "method": "pc_algorithm",
        "n_samples": anomaly_matrix.shape[0] if anomaly_matrix is not None else 0,
        "n_variables": len(node_labels),
        "available": False,
        "error": None,
    }

    if not _load_causallearn():
        result["error"] = "causal-learn not installed"
        return result
    result["available"] = True

    logger.info(
        f"PC algorithm invoked: matrix_shape={anomaly_matrix.shape if anomaly_matrix is not None else None} "
        f"n_labels={len(node_labels)} labels={node_labels} alpha={alpha}"
    )

    T, N = anomaly_matrix.shape
    if T < 20:
        result["error"] = f"Too few time steps ({T}) for reliable PC. Need ≥ 20."
        return result

    if N < 2:
        result["error"] = "Need ≥ 2 variables for causal discovery."
        return result

    # Replace NaN/inf
    data = np.nan_to_num(anomaly_matrix, nan=0.0, posinf=1.0, neginf=0.0)

    try:
        cg = _pc(
            data,
            alpha=alpha,
            indep_test=_fisherz,
            mvpc=False,   # no missing values
            correction_name=None,
        )

        # Extract edges from the graph
        # cg.G.graph is an NxN matrix where:
        #   -1 at [i,j] means i --> j
        #    1 at [i,j] means i <-- j
        #    0 means no edge
        adj_matrix = cg.G.graph
        edges = []

        for i in range(N):
            for j in range(N):
                if i == j:
                    continue
                val_ij = adj_matrix[i, j]
                val_ji = adj_matrix[j, i]
                if val_ij == -1 and val_ji == 1:
                    # Directed: i --> j
                    edges.append({
                        "src": node_labels[i],
                        "dst": node_labels[j],
                        "direction": "directed",
                        "weight": 1.0,
                    })
                elif val_ij == -1 and val_ji == -1:
                    # Undirected (skeleton edge, direction not identified)
                    edges.append({
                        "src": node_labels[i],
                        "dst": node_labels[j],
                        "direction": "undirected",
                        "weight": 0.5,
                    })

        result["edges"] = edges
        result["adjacency"] = adj_matrix.tolist()
        logger.info(
            f"PC algorithm: {len(edges)} edges found "
            f"({T} samples x {N} variables)"
        )

    except Exception as e:
        logger.error(f"PC algorithm failed: {e}")
        result["error"] = str(e)

    return result
