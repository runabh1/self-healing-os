#!/usr/bin/env python3
"""
Node Agent — FastAPI service that exposes live process metrics,
anomaly scores, and triggers remediation.

Run from the node_agent/ directory:
    python agent.py --config config.yaml --skip-baseline
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Optional

import uvicorn
import yaml
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# ── Local imports (relative, so no sys.path hacks needed) ──────────────
from collector.collector_interface import ProcessMetric, create_collector
from anomaly.baseline import BaselineProfiler
from anomaly.scorer import LocalAnomalyScorer
from graph.local_graph import LocalGraphBuilder

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("node_agent")

# ── FastAPI app ─────────────────────────────────────────────────────────
app = FastAPI(title="Node Agent", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Global shared state ─────────────────────────────────────────────────
METRIC_WINDOW: deque = deque(maxlen=60)
METRIC_LOCK = threading.Lock()

COLLECTOR = None
SCORER: Optional[LocalAnomalyScorer] = None
PROFILER: Optional[BaselineProfiler] = None
GRAPH_BUILDER: Optional[LocalGraphBuilder] = None
CONFIG: dict = {}
NODE_ID: str = "node0"
START_TIME: float = time.time()
COLLECTOR_TYPE: str = "proc"
BASELINE_COMPLETE: bool = False


# ── Pydantic models ─────────────────────────────────────────────────────
class RemediateRequest(BaseModel):
    action: str
    target_service: str
    reason: str = ""


class RemediateResponse(BaseModel):
    success: bool
    action: str
    target_service: str
    output: str
    timestamp: float


# ── Background collection loop ──────────────────────────────────────────
def collection_loop(interval_sec: float = 1.0) -> None:
    global BASELINE_COMPLETE

    logger.info(f"Collection loop started (interval={interval_sec}s)")

    while True:
        try:
            if COLLECTOR is None:
                time.sleep(interval_sec)
                continue

            metrics = COLLECTOR.collect()

            # Feed baseline profiler while training
            if PROFILER and PROFILER.is_training:
                PROFILER.observe(metrics)
                PROFILER.is_finished()  # triggers finalize when done

            # Score once profiler is done
            if SCORER and not PROFILER.is_training:
                scores, importances = SCORER.score(metrics)
                for m in metrics:
                    m.anomaly_score = scores.get(m.pid, 0.0)
                    m.is_anomalous = m.anomaly_score >= SCORER.threshold
                    if m.is_anomalous:
                        m._importances = importances.get(m.pid, {})
                BASELINE_COMPLETE = True

            # Update dependency graph
            if GRAPH_BUILDER:
                GRAPH_BUILDER.update(metrics)

            with METRIC_LOCK:
                METRIC_WINDOW.append(metrics)

        except Exception as e:
            logger.error(f"Collection loop error: {e}", exc_info=True)

        time.sleep(interval_sec)


# ── API endpoints ───────────────────────────────────────────────────────
@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "node_id": NODE_ID,
        "uptime_sec": round(time.time() - START_TIME, 1),
        "collector_type": COLLECTOR_TYPE,
        "baseline_complete": BASELINE_COMPLETE,
        "scorer_ready": SCORER is not None,
        "metric_window_size": len(METRIC_WINDOW),
        "timestamp": time.time(),
    }


@app.get("/metrics")
def get_metrics() -> dict:
    with METRIC_LOCK:
        if not METRIC_WINDOW:
            return {"node_id": NODE_ID, "processes": [], "graph": {}, "timestamp": time.time()}
        latest = list(METRIC_WINDOW)[-1]

    processes = []
    for m in latest:
        d = {
            "pid": m.pid,
            "name": m.name,
            "node_id": m.node_id,
            "timestamp": m.timestamp,
            "rss_bytes": m.rss_bytes,
            "fd_count": m.fd_count,
            "cpu_pct": m.cpu_pct,
            "memory_growth_rate": m.memory_growth_rate,
            "fd_growth_rate": m.fd_growth_rate,
            "futex_latency_us": m.futex_latency_us,
            "connect_latency_us": m.connect_latency_us,
            "tcp_connections": m.tcp_connections,
            "tcp_listen_addrs": getattr(m, "tcp_listen_addrs", []),
            "tcp_remote_addrs": getattr(m, "tcp_remote_addrs", []),
            "anomaly_score": getattr(m, "anomaly_score", 0.0),
            "is_anomalous": getattr(m, "is_anomalous", False),
            "collector_type": m.collector_type,
        }
        if d["is_anomalous"] and hasattr(m, "_importances"):
            d["feature_importances"] = m._importances
        processes.append(d)

    processes.sort(key=lambda x: x["anomaly_score"], reverse=True)
    graph_data = GRAPH_BUILDER.to_dict() if GRAPH_BUILDER else {}

    return {
        "node_id": NODE_ID,
        "processes": processes,
        "graph": graph_data,
        "timestamp": time.time(),
        "collector_type": COLLECTOR_TYPE,
    }


@app.get("/metrics/history")
def get_metrics_history() -> dict:
    with METRIC_LOCK:
        window = list(METRIC_WINDOW)
    history = []
    for snapshot in window:
        history.append({
            "timestamp": snapshot[0].timestamp if snapshot else 0,
            "processes": [
                {
                    "pid": m.pid,
                    "name": m.name,
                    "anomaly_score": getattr(m, "anomaly_score", 0.0),
                    "rss_bytes": m.rss_bytes,
                    "cpu_pct": m.cpu_pct,
                }
                for m in snapshot
            ],
        })
    return {"node_id": NODE_ID, "history": history}


@app.post("/remediate", response_model=RemediateResponse)
def remediate(req: RemediateRequest) -> RemediateResponse:
    logger.warning(f"REMEDIATE: action={req.action} service={req.target_service}")
    output = ""
    success = False

    allowed_actions = CONFIG.get("allowed_actions", ["restart", "throttle", "rollback"])
    if req.action not in allowed_actions:
        raise HTTPException(status_code=403, detail=f"Action not allowed: {req.action}")

    if req.action == "restart":
        r = subprocess.run(
            ["systemctl", "restart", req.target_service],
            capture_output=True, text=True, timeout=30,
        )
        output = r.stdout + r.stderr
        success = r.returncode == 0

    elif req.action == "throttle":
        cgroup = req.target_service.replace(".service", "")
        r = subprocess.run(
            ["cgset", "-r", "cpu.cfs_quota_us=50000", cgroup],
            capture_output=True, text=True, timeout=10,
        )
        output = r.stdout + r.stderr
        success = r.returncode == 0

    elif req.action == "rollback":
        output = f"[DRY RUN] Would roll back config for {req.target_service}"
        success = True

    else:
        raise HTTPException(status_code=400, detail=f"Unknown action: {req.action}")

    return RemediateResponse(
        success=success,
        action=req.action,
        target_service=req.target_service,
        output=output.strip(),
        timestamp=time.time(),
    )


# ── Startup ─────────────────────────────────────────────────────────────
def main() -> None:
    global COLLECTOR, SCORER, PROFILER, GRAPH_BUILDER, CONFIG, NODE_ID, COLLECTOR_TYPE

    parser = argparse.ArgumentParser(description="Causal Self-Healing OS — Node Agent")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--skip-baseline", action="store_true")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    if Path(args.config).exists():
        with open(args.config) as f:
            CONFIG = yaml.safe_load(f) or {}
    else:
        logger.warning(f"Config {args.config} not found — using defaults")
        CONFIG = {}

    NODE_ID = os.environ.get("NODE_ID") or CONFIG.get("node_id", "node0")
    interval = CONFIG.get("collection_interval_sec", 1.0)
    baseline_min = CONFIG.get("baseline_minutes", 2.0)
    threshold = CONFIG.get("anomaly_threshold", 0.6)

    # Collector
    tracked = CONFIG.get("tracked_services", [])  # [] = all processes
    if tracked:
        logger.info(f"Service filter active — tracking only: {tracked}")
    else:
        logger.info("No service filter — monitoring all processes (set tracked_services in config to restrict)")
    COLLECTOR = create_collector(
        node_id=NODE_ID,
        collection_interval_ms=int(interval * 1000),
        force_proc=CONFIG.get("force_proc", False),
        tracked_services=tracked,
    )
    COLLECTOR_TYPE = COLLECTOR.collector_type
    COLLECTOR.start()
    logger.info(f"Collector started: {COLLECTOR_TYPE}")

    # Graph
    GRAPH_BUILDER = LocalGraphBuilder(node_id=NODE_ID)

    # Baseline + Scorer
    PROFILER = BaselineProfiler(duration_minutes=baseline_min)
    if args.skip_baseline:
        PROFILER.skip_training()
        logger.info("Baseline skipped — using fallback thresholds.")
    else:
        logger.info(f"Baseline collection: {baseline_min:.1f} min ...")

    SCORER = LocalAnomalyScorer(profiler=PROFILER, threshold=threshold)

    # Background thread
    t = threading.Thread(target=collection_loop, args=(interval,), daemon=True)
    t.start()

    host = CONFIG.get("host", args.host)
    port = CONFIG.get("port", args.port)
    logger.info(f"Node agent {NODE_ID} starting on {host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
