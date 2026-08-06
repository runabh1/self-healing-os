"""
Granger Causality Wrapper — temporal causal discovery from anomaly time-series.

Tests the hypothesis: "Does process A's anomaly score history help predict
process B's anomaly score?" (Granger, 1969)

For each directed pair (A→B):
  - Fits a restricted VAR model: B ~ B_lagged
  - Fits an unrestricted VAR model: B ~ B_lagged + A_lagged
  - F-test: if unrestricted is significantly better → A Granger-causes B

We test lags 1–4 (covers 1–4 collection cycles, typically 1–8 seconds).
Significance threshold: α = 0.05.

Output: directed edges where Granger causality is detected, with
        the minimum p-value across tested lag orders.
"""

from __future__ import annotations

import logging
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)

STATSMODELS_AVAILABLE: Optional[bool] = None
_grangercausalitytests = None


def _load_statsmodels() -> bool:
    """Load statsmodels only when Granger analysis is actually invoked."""
    global STATSMODELS_AVAILABLE, _grangercausalitytests
    if STATSMODELS_AVAILABLE is not None:
        return STATSMODELS_AVAILABLE
    try:
        from statsmodels.tsa.stattools import grangercausalitytests
    except ImportError:
        STATSMODELS_AVAILABLE = False
        logger.warning(
            "statsmodels not installed. Granger causality unavailable. "
            "Install with: pip install statsmodels"
        )
        return False
    _grangercausalitytests = grangercausalitytests
    STATSMODELS_AVAILABLE = True
    return True

MAX_LAGS = 4
ALPHA = 0.05


def run_granger(
    anomaly_matrix: np.ndarray,
    node_labels: list[str],
    max_lag: int = MAX_LAGS,
    alpha: float = ALPHA,
) -> dict:
    """
    Run pairwise Granger causality tests on all directed pairs.

    Args:
        anomaly_matrix: Shape (T, N) — T timesteps, N processes.
        node_labels:    List of N process identifiers.
        max_lag:        Maximum number of lags to test. Default 4.
        alpha:          Significance threshold. Default 0.05.

    Returns:
        {
            "edges": [{"src": ..., "dst": ..., "min_pvalue": ..., "lag": ...}],
            "pvalue_matrix": [[...]] NxN (min p-value for A→B),
            "method": "granger",
            "available": bool,
        }
    """
    result = {
        "edges": [],
        "pvalue_matrix": [],
        "method": "granger",
        "n_samples": anomaly_matrix.shape[0] if anomaly_matrix is not None else 0,
        "n_variables": len(node_labels),
        "available": False,
        "error": None,
    }

    if not _load_statsmodels():
        result["error"] = "statsmodels not installed"
        return result
    result["available"] = True

    logger.info(
        f"Granger invoked: matrix_shape={anomaly_matrix.shape if anomaly_matrix is not None else None} "
        f"n_labels={len(node_labels)} labels={node_labels} max_lag={max_lag} alpha={alpha}"
    )

    T, N = anomaly_matrix.shape
    if T < max_lag + 5:
        result["error"] = (
            f"Too few time steps ({T}) for Granger with max_lag={max_lag}. "
            f"Need ≥ {max_lag + 5}."
        )
        return result

    data = np.nan_to_num(anomaly_matrix, nan=0.0, posinf=1.0, neginf=0.0)

    pvalue_matrix = np.ones((N, N))
    lag_matrix = np.zeros((N, N), dtype=int)
    edges = []

    for j in range(N):  # effect variable (B)
        for i in range(N):  # cause variable (A)
            if i == j:
                continue

            # grangercausalitytests expects a 2-column matrix: [effect, cause]
            test_data = np.column_stack([data[:, j], data[:, i]])

            # Skip if either series has zero variance
            if np.std(test_data[:, 0]) < 1e-10 or np.std(test_data[:, 1]) < 1e-10:
                continue

            try:
                test_results = _grangercausalitytests(
                    test_data,
                    maxlag=max_lag,
                    verbose=False,
                )

                # Extract minimum p-value across all tested lags
                min_pval = 1.0
                best_lag = 1
                for lag in range(1, max_lag + 1):
                    # ssr_ftest is the F-test; ssr_chi2test is chi-squared test
                    lag_result = test_results[lag]
                    ftest_pval = lag_result[0]["ssr_ftest"][1]
                    if ftest_pval < min_pval:
                        min_pval = ftest_pval
                        best_lag = lag

                pvalue_matrix[i, j] = min_pval
                lag_matrix[i, j] = best_lag

                if min_pval < alpha:
                    # A (index i) Granger-causes B (index j)
                    edges.append({
                        "src": node_labels[i],
                        "dst": node_labels[j],
                        "min_pvalue": float(min_pval),
                        "lag": int(best_lag),
                        "weight": float(1.0 - min_pval),  # stronger edge = lower p-value
                        "direction": "directed",
                    })
                    logger.debug(
                        f"Granger: {node_labels[i]} → {node_labels[j]} "
                        f"(p={min_pval:.4f}, lag={best_lag})"
                    )

            except Exception as e:
                logger.debug(f"Granger test {i}→{j} failed: {e}")
                continue

    result["edges"] = edges
    result["pvalue_matrix"] = pvalue_matrix.tolist()
    logger.info(
        f"Granger causality: {len(edges)} significant edges "
        f"(α={alpha}, max_lag={max_lag}, {T} samples x {N} variables)"
    )

    return result
