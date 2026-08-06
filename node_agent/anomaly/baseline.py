"""
Baseline Profiler — Pure Python, no scikit-learn.
Records metrics during a quiet state to compute mean/std per process.
"""

from __future__ import annotations
import time
import math
import logging
from collections import defaultdict

logger = logging.getLogger("baseline")


class BaselineProfiler:
    def __init__(self, duration_minutes: float = 2.0, model_path: str = "/tmp/node_baseline.json"):
        self.duration_sec = int(duration_minutes * 60)
        self.model_path = model_path
        self.metrics_history: dict[int, list] = defaultdict(list)
        self.is_training = True
        self.start_time = time.time()
        self.baseline_stats: dict[int, list] = {}  # pid -> [(mean, std), ...]

    def is_finished(self) -> bool:
        if not self.is_training:
            return True
        if time.time() - self.start_time >= self.duration_sec:
            self._finalize()
            return True
        return False

    def observe(self, metrics: list) -> None:
        if not self.is_training:
            return
        elapsed = time.time() - self.start_time
        remaining = self.duration_sec - elapsed
        # Log progress every 30 seconds
        if int(elapsed) % 30 == 0 and int(elapsed) > 0:
            logger.info(
                f"Baseline in progress: {elapsed:.0f}s/{self.duration_sec}s elapsed "
                f"({len(self.metrics_history)} processes observed, "
                f"{remaining:.0f}s remaining)"
            )
        for m in metrics:
            row = [
                m.cpu_pct,
                m.rss_bytes,
                m.fd_count,
                m.memory_growth_rate,
                m.fd_growth_rate,
            ]
            self.metrics_history[m.pid].append(row)

    def _finalize(self) -> None:
        self.is_training = False
        logger.info(f"Baseline done. Analyzing {len(self.metrics_history)} processes.")
        for pid, history in self.metrics_history.items():
            if len(history) < 2:
                continue
            n = len(history[0])
            stats = []
            for f in range(n):
                vals = [row[f] for row in history]
                mean = sum(vals) / len(vals)
                std = math.sqrt(sum((x - mean) ** 2 for x in vals) / len(vals))
                if std < 1e-6:
                    std = max(mean * 0.05, 1.0)
                stats.append((mean, std))
            self.baseline_stats[pid] = stats

        self.metrics_history.clear()
        logger.info(f"Baseline stats computed for {len(self.baseline_stats)} processes.")

        # Log trained stats for top 10 processes by RSS mean (for verification)
        feature_names = ["cpu_pct", "rss_bytes", "fd_count", "mem_rate", "fd_rate"]
        sorted_pids = sorted(
            self.baseline_stats.keys(),
            key=lambda p: self.baseline_stats[p][1][0],  # sort by rss mean
            reverse=True,
        )
        logger.info("=== BASELINE STATS (top 10 by RSS) ===")
        for pid in sorted_pids[:10]:
            stats = self.baseline_stats[pid]
            parts = ", ".join(
                f"{feature_names[i]}=({stats[i][0]:.2g}±{stats[i][1]:.2g})"
                for i in range(len(stats))
            )
            logger.info(f"  pid={pid}: {parts}")
        logger.info("=== END BASELINE STATS ===")

    def skip_training(self) -> None:
        self.is_training = False
        self.baseline_stats = {}
        logger.warning(
            "Baseline training SKIPPED — using fallback thresholds. "
            "Anomaly scores will be less accurate for processes with unusual "
            "baseline resource usage. Consider running without --skip-baseline "
            "for 2+ minutes on a quiet system."
        )

    def get_baseline(self) -> dict:
        return self.baseline_stats
