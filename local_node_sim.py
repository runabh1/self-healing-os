#!/usr/bin/env python3
"""
local_node_sim.py — Three simulated node agents in a single process.

Runs on localhost:10000 (node1), localhost:10001 (node2), localhost:10002 (node3).
Each exposes GET /metrics, GET /health, POST /remediate.

Fault injection:
  POST http://localhost:10000/inject
  Body: {"fault": "memory_leak"|"fd_exhaustion"|"cpu_spike"|"none", "duration_sec": 60}

The injected fault raises anomaly scores on several processes,
letting the aggregator detect an incident and populate the dashboard.
"""

from __future__ import annotations

import math
import random
import threading
import time
from typing import Optional

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# ── Per-node state ──────────────────────────────────────────────────────────

NODES = {
    "node1": {"port": 18000},
    "node2": {"port": 18001},
    "node3": {"port": 18002},
}

_LOCK = threading.Lock()

# Fault state shared across apps
FAULT_STATE: dict[str, dict] = {
    "node1": {"fault": None, "started": 0.0, "duration": 0},
    "node2": {"fault": None, "started": 0.0, "duration": 0},
    "node3": {"fault": None, "started": 0.0, "duration": 0},
}

# Tick counter drives signal variation
_TICK: int = 0
_START: float = time.time()

# ── Process templates per node ──────────────────────────────────────────────

BASE_PROCS = {
    "node1": [
        {"pid": 1001, "name": "nginx",      "base_rss": 52_428_800,  "base_cpu": 1.2,  "base_fd": 32},
        {"pid": 1002, "name": "postgres",   "base_rss": 209_715_200, "base_cpu": 3.5,  "base_fd": 64},
        {"pid": 1003, "name": "redis-server","base_rss": 10_485_760, "base_cpu": 0.4,  "base_fd": 20},
        {"pid": 1004, "name": "sshd",       "base_rss": 5_242_880,   "base_cpu": 0.1,  "base_fd": 8},
        {"pid": 1005, "name": "python3",    "base_rss": 31_457_280,  "base_cpu": 5.0,  "base_fd": 28},
    ],
    "node2": [
        {"pid": 2001, "name": "apache2",    "base_rss": 83_886_080,  "base_cpu": 2.1,  "base_fd": 48},
        {"pid": 2002, "name": "mysql",      "base_rss": 314_572_800, "base_cpu": 4.2,  "base_fd": 80},
        {"pid": 2003, "name": "memcached",  "base_rss": 20_971_520,  "base_cpu": 0.6,  "base_fd": 16},
        {"pid": 2004, "name": "node",       "base_rss": 104_857_600, "base_cpu": 6.0,  "base_fd": 56},
        {"pid": 2005, "name": "cron",       "base_rss": 2_097_152,   "base_cpu": 0.05, "base_fd": 4},
    ],
    "node3": [
        {"pid": 3001, "name": "prometheus", "base_rss": 62_914_560,  "base_cpu": 1.8,  "base_fd": 40},
        {"pid": 3002, "name": "grafana",    "base_rss": 94_371_840,  "base_cpu": 2.3,  "base_fd": 52},
        {"pid": 3003, "name": "alertmanager","base_rss":15_728_640,  "base_cpu": 0.3,  "base_fd": 12},
        {"pid": 3004, "name": "jaeger",     "base_rss": 78_643_200,  "base_cpu": 3.1,  "base_fd": 44},
        {"pid": 3005, "name": "fluentd",    "base_rss": 41_943_040,  "base_cpu": 1.5,  "base_fd": 36},
    ],
}

# ── Anomaly score computation ───────────────────────────────────────────────

def _base_noise(t: float) -> float:
    """Low-frequency background noise 0–0.1."""
    return 0.05 + 0.05 * math.sin(t * 0.3)


def _proc_metrics(node_id: str, proc: dict, t: float, fault_state: dict) -> dict:
    """Return a realistic metric snapshot for one process."""
    pid    = proc["pid"]
    name   = proc["name"]
    fault  = fault_state.get("fault")
    started= fault_state.get("started", 0.0)
    dur    = fault_state.get("duration", 0)

    age    = t - started            # seconds since fault started
    active = fault is not None and age >= 0 and age < dur

    rss   = proc["base_rss"]
    cpu   = proc["base_cpu"]
    fd    = proc["base_fd"]
    score = _base_noise(t + pid)   # baseline noise

    mem_growth = 0.0
    fd_growth  = 0.0

    # Inject fault signal on first 2 procs of the node (root + cascade victim)
    if active:
        procs_list = BASE_PROCS[node_id]
        is_root    = proc == procs_list[0]
        is_victim  = proc == procs_list[1]

        if fault == "memory_leak" and is_root:
            leak_mb   = min(age * 12, 800)           # 12 MB/s up to 800 MB
            rss      += int(leak_mb * 1_048_576)
            mem_growth= 12.0 + random.gauss(0, 0.5)
            cpu      += leak_mb * 0.02
            score     = min(0.55 + age * 0.025 + random.gauss(0, 0.02), 0.98)

        elif fault == "memory_leak" and is_victim:
            # Cascade: victim gets memory pressure ~10s later
            if age > 10:
                rss  += int(min((age - 10) * 3, 200) * 1_048_576)
                score = min(0.52 + (age - 10) * 0.015, 0.85)

        elif fault == "fd_exhaustion" and is_root:
            fd       += int(min(age * 80, 60000))    # 80 fd/s up to 60k
            fd_growth = 80.0 + random.gauss(0, 3.0)
            score     = min(0.55 + age * 0.02 + random.gauss(0, 0.02), 0.97)

        elif fault == "fd_exhaustion" and is_victim:
            if age > 8:
                fd   += int(min((age - 8) * 20, 5000))
                score = min(0.51 + (age - 8) * 0.012, 0.80)

        elif fault == "cpu_spike" and is_root:
            cpu      += min(age * 4, 95.0)
            score     = min(0.55 + age * 0.03, 0.96)

        elif fault == "cpu_spike" and is_victim:
            if age > 5:
                cpu  += min((age - 5) * 2, 40.0)
                score = min(0.50 + (age - 5) * 0.02, 0.82)

    # Add jitter to all non-faulted metrics
    rss   = max(0, rss + random.randint(-1_000_000, 1_000_000))
    cpu   = max(0.0, cpu + random.gauss(0, 0.2))
    fd    = max(1, fd + random.randint(-2, 2))

    anomalous = score >= 0.5

    return {
        "pid":                pid,
        "name":               name,
        "node_id":            node_id,
        "timestamp":          t,
        "rss_bytes":          rss,
        "fd_count":           fd,
        "cpu_pct":            round(cpu, 2),
        "memory_growth_rate": round(mem_growth, 3),
        "fd_growth_rate":     round(fd_growth, 3),
        "futex_latency_us":   round(random.gauss(50, 10), 1),
        "connect_latency_us": round(random.gauss(200, 30), 1),
        "tcp_connections":    random.randint(5, 40),
        "anomaly_score":      round(min(max(score, 0.0), 1.0), 4),
        "is_anomalous":       anomalous,
        "collector_type":     "simulated",
        **({"feature_importances": {
                "rss_bytes":    round(mem_growth / 15.0, 3),
                "fd_count":     round(fd_growth / 90.0, 3),
                "cpu_pct":      round(min(cpu / 100.0, 1.0), 3),
            }} if anomalous else {}),
    }


# ── FastAPI factory ─────────────────────────────────────────────────────────

class InjectRequest(BaseModel):
    fault: str = "none"          # memory_leak | fd_exhaustion | cpu_spike | none
    duration_sec: int = 60


def make_app(node_id: str) -> FastAPI:
    app = FastAPI(title=f"Node Simulator — {node_id}")
    app.add_middleware(CORSMiddleware, allow_origins=["*"],
                       allow_methods=["*"], allow_headers=["*"])

    start_time = time.time()

    @app.get("/health")
    def health():
        fs = FAULT_STATE[node_id]
        return {
            "status": "ok",
            "node_id": node_id,
            "uptime_sec": round(time.time() - start_time, 1),
            "collector_type": "simulated",
            "baseline_complete": True,
            "scorer_ready": True,
            "metric_window_size": 60,
            "active_fault": fs["fault"],
            "timestamp": time.time(),
        }

    @app.get("/metrics")
    def metrics():
        t = time.time()
        fs = FAULT_STATE[node_id]
        procs = [_proc_metrics(node_id, p, t, fs) for p in BASE_PROCS[node_id]]
        procs.sort(key=lambda x: x["anomaly_score"], reverse=True)

        # Build a simple graph: each proc connects to next (dependency chain)
        edges = []
        pids = [p["pid"] for p in BASE_PROCS[node_id]]
        for i in range(len(pids) - 1):
            edges.append({"src": pids[i], "dst": pids[i+1],
                          "edge_type": "resource", "weight": 0.6})

        return {
            "node_id": node_id,
            "processes": procs,
            "graph": {"nodes": pids, "edges": edges},
            "timestamp": t,
            "collector_type": "simulated",
        }

    @app.post("/inject")
    def inject(req: InjectRequest):
        fault = req.fault if req.fault != "none" else None
        with _LOCK:
            FAULT_STATE[node_id]["fault"]    = fault
            FAULT_STATE[node_id]["started"]  = time.time()
            FAULT_STATE[node_id]["duration"] = req.duration_sec if fault else 0
        if fault:
            # Auto-clear after duration
            def _auto_clear():
                time.sleep(req.duration_sec)
                with _LOCK:
                    if FAULT_STATE[node_id]["fault"] == fault:
                        FAULT_STATE[node_id]["fault"] = None
            threading.Thread(target=_auto_clear, daemon=True).start()
        return {"ok": True, "node_id": node_id, "fault": fault,
                "duration_sec": req.duration_sec}

    @app.post("/remediate")
    def remediate():
        return {"success": True, "action": "simulated", "output": "OK (simulated)",
                "timestamp": time.time()}

    return app


# ── Multi-server launcher ───────────────────────────────────────────────────

def _serve(node_id: str, port: int) -> None:
    app = make_app(node_id)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


def main():
    stop_evt = threading.Event()
    threads = []
    for node_id, cfg in NODES.items():
        # Non-daemon so process stays alive while they run
        t = threading.Thread(target=_serve, args=(node_id, cfg["port"]), name=node_id)
        t.daemon = False
        t.start()
        threads.append(t)
        print(f"[SIM] {node_id} -> http://127.0.0.1:{cfg['port']}")

    print("[SIM] All 3 node simulators running. Ctrl+C to stop.")
    print('[SIM] Inject: POST http://127.0.0.1:18000/inject  {"fault":"memory_leak","duration_sec":90}')
    try:
        for t in threads:
            t.join()
    except KeyboardInterrupt:
        print("[SIM] Stopped.")


if __name__ == "__main__":
    main()
