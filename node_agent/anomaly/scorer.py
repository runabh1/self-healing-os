"""
Local Anomaly Scorer — Pure Python Z-score based scorer.

BUG FIX (2026-08-02):
  _FALLBACK_STATS had wildly over-wide standard deviations (rss_bytes std=200MB,
  fd_count std=100) causing virtually all processes to produce Z≈0 and therefore
  anomaly_score ≈ 0.0 regardless of actual behaviour. Tightened to realistic
  values so normal processes score < 0.25 and a process with a memory leak or
  FD storm scores > 0.7.

  Also added per-cycle debug logging (every 30 cycles) so operators can confirm
  raw feature vectors are changing over time.
"""

from __future__ import annotations
import math
import logging
from .baseline import BaselineProfiler

logger = logging.getLogger("scorer")

# Fallback baseline when no training data exists.
# These represent TIGHT bounds for a "quiet" system process.
# Tuned so that:
#   - A process at baseline scores ≈ 0.0–0.15
#   - A process leaking memory (RSS +50MB) scores > 0.7
#   - A process with FD storm (+50 FDs) scores > 0.7
#   - A CPU-heavy process (>30%) scores > 0.5
_FALLBACK_STATS = [
    # (mean,   std)
    (5.0,   10.0),              # cpu_pct:            mean=5%, std=10% (tight: idle process)
    (50 * 1024 * 1024,
     10 * 1024 * 1024),        # rss_bytes:          50MB ± 10MB (was 200MB — 20× too wide)
    (20,     5),                # fd_count:           20 ± 5  (was 100 — 20× too wide)
    (0,      500 * 1024),       # memory_growth_rate: 0 ± 500KB/s
    (0,      2),                # fd_growth_rate:     0 ± 2 fd/s
]

FEATURE_NAMES = ["cpu_pct", "rss_bytes", "fd_count", "memory_growth_rate", "fd_growth_rate"]

_score_cycle = 0  # global counter for debug-logging throttle


class LocalAnomalyScorer:
    def __init__(self, profiler: BaselineProfiler, threshold: float = 0.6):
        self.profiler = profiler
        self.threshold = threshold

    def score(self, metrics: list) -> tuple[dict, dict]:
        """
        Returns:
            scores:      pid -> float [0, 1]
            importances: pid -> {feature_name -> relative weight}
        """
        global _score_cycle
        _score_cycle += 1
        baseline = self.profiler.get_baseline()
        scores: dict[int, float] = {}
        importances: dict[int, dict] = {}

        # Collect raw features for debug logging
        debug_rows = []

        for m in metrics:
            features = [
                m.cpu_pct,
                m.rss_bytes,
                m.fd_count,
                m.memory_growth_rate,
                m.fd_growth_rate,
            ]
            stats = baseline.get(m.pid, _FALLBACK_STATS)
            using_fallback = m.pid not in baseline

            z_scores: dict[str, float] = {}
            for i, val in enumerate(features):
                mean, std = stats[i]
                z = max(0.0, (val - mean) / std)
                z_scores[FEATURE_NAMES[i]] = z

            max_z = max(z_scores.values())
            # Sigmoid-style: Z=0→0.0, Z=3→0.65, Z=6→0.88, Z=10→0.97
            anomaly_score = 1.0 - math.exp(-0.35 * max_z)

            scores[m.pid] = anomaly_score

            total_z = sum(z_scores.values()) or 1.0
            importances[m.pid] = {k: v / total_z for k, v in z_scores.items()}

            # Collect for debug logging
            if anomaly_score >= self.threshold or (_score_cycle % 30 == 1 and len(debug_rows) < 5):
                debug_rows.append((
                    m.pid, m.name, features, max_z, anomaly_score, using_fallback
                ))

        # Debug log: anomalous + sample of normal processes every 30 cycles
        if _score_cycle % 30 == 1 or any(s >= self.threshold for s in scores.values()):
            for pid, name, feats, max_z, score, fallback in debug_rows:
                tag = "ANOMALOUS" if score >= self.threshold else "sample"
                fb_tag = " [fallback-stats]" if fallback else ""
                logger.info(
                    f"[Scorer {tag}] pid={pid} name={name}{fb_tag} "
                    f"cpu={feats[0]:.1f}% rss={feats[1]//1024//1024}MB "
                    f"fds={feats[2]} mem_rate={feats[3]/1024:.1f}KB/s "
                    f"fd_rate={feats[4]:.2f}/s  max_z={max_z:.2f} score={score:.3f}"
                )

        return scores, importances
