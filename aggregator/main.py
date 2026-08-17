#!/usr/bin/env python3
"""
Aggregator — Central orchestrator for the Causal Self-Healing OS system.

Runs:
  - Node poller (async, polls /metrics from all registered nodes every 1-2s)
  - Global graph builder (merges per-node graphs into one)
  - Causal engine (PC + Granger, run on anomalous subgraph)
  - Root-cause ranker + confidence-gated dispatcher
  - Counterfactual validator (background async tasks per incident)
  - FastAPI server exposing /graph, /incidents, WS /live

Usage:
  python main.py --config config.yaml
  python main.py --config config.yaml --dry-run  # log remediations, don't send

BUG FIXES (2026-08-02):
  FIX 3: Raised minimum anomalous nodes for incident creation from 1 → 2.
          With 1 anomalous node causal inference is undefined (you can't infer
          causality from a single time series). This was the root cause of
          "115 naive restarts / 19 saved" — incidents were firing on every
          single anomalous process, not on actual cascading failures.
  FIX 6: Call GRAPH_BUILDER.mark_root_cause() after dispatcher identifies top
          candidate, so graph nodes carry the is_root_cause flag for frontend
          coloring (purple node in dashboard).
  FIX 7: Added explicit log when validator task is created, and log when it
          is skipped (helps distinguish "not wired" from "not triggered yet").
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Optional
import os

import uvicorn
import yaml
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

sys.path.insert(0, str(Path(__file__).parent.parent))
from aggregator.causal.causal_engine import CausalEngine
from aggregator.graph_builder import GlobalGraphBuilder
from aggregator.poller import NodePoller
from aggregator.remediation.dispatcher import HIGH_THRESHOLD, MED_THRESHOLD, RemediationDispatcher
from aggregator.remediation.ranker import RootCauseRanker
from aggregator.remediation.validator import CounterfactualValidator
from aggregator.store.incident_store import AnomalyEntry, Incident, IncidentStatus, IncidentStore, ValidationOutcome

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("aggregator")

# ---------------------------------------------------------------------------
# Global shared objects
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Causal Self-Healing OS — Aggregator",
    version="1.0.0",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

GRAPH_BUILDER = GlobalGraphBuilder()
INCIDENT_STORE = IncidentStore()
CAUSAL_ENGINE: Optional[CausalEngine] = None
RANKER: Optional[RootCauseRanker] = None
DISPATCHER: Optional[RemediationDispatcher] = None
VALIDATOR: Optional[CounterfactualValidator] = None
POLLER: Optional[NodePoller] = None
CONFIG: dict = {}

# Rolling anomaly score history per node_key (for causal analysis)
# {node_key: deque([score_t0, score_t1, ...])}
SCORE_HISTORY: dict[str, deque] = defaultdict(lambda: deque(maxlen=120))
SCORE_HISTORY_LOCK = asyncio.Lock()

# Anomaly onset times: {node_key: first_anomalous_timestamp}
ONSET_TIMES: dict[str, float] = {}

# ── Predictive Early-Warning (Section 4 requirement) ──────────────────────────
# A node is flagged PREDICTED_RISK when its slope (linear trend over the last
# EARLY_WARNING_WINDOW samples) implies it will cross the anomaly threshold
# within EARLY_WARNING_HORIZON_SEC seconds — even though it hasn't yet.
# This satisfies the problem statement: "predict failures BEFORE they occur".
PREDICTED_RISK_KEYS: dict[str, dict] = {}   # node_key → {slope, eta_sec, flagged_at}
EARLY_WARNING_WINDOW: int = 10              # samples to compute slope over
EARLY_WARNING_MIN_SLOPE: float = 0.015     # min score/sample to trigger (~0.03/s at 2s interval)
EARLY_WARNING_HORIZON_SEC: float = 30.0    # flag if crossing predicted within 30s


def compute_slope(series: list[float]) -> float:
    """Least-squares slope of a score series. Positive = rising."""
    n = len(series)
    if n < 2:
        return 0.0
    x_mean = (n - 1) / 2.0
    y_mean = sum(series) / n
    num = sum((i - x_mean) * (series[i] - y_mean) for i in range(n))
    den = sum((i - x_mean) ** 2 for i in range(n))
    return num / den if den > 1e-10 else 0.0

# WebSocket clients for live streaming
WS_CLIENTS: set[WebSocket] = set()
WS_LOCK = asyncio.Lock()

# Active incident detection state
INCIDENT_COOLDOWN_SEC = 30.0  # don't create new incident within this window
LAST_INCIDENT_TIME: float = 0.0
ANOMALY_SCORE_THRESHOLD: float = 0.5

# FIX 3: minimum number of DISTINCT anomalous nodes required before creating
# an incident. Set to 2 because causal inference is meaningless with a single
# node — you can't determine causality from one time series alone.
MIN_ANOMALOUS_FOR_INCIDENT: int = 2

START_TIME = time.time()

# Loop counter for debug-logging throttle
_loop_cycle: int = 0


# ---------------------------------------------------------------------------
# WebSocket broadcast
# ---------------------------------------------------------------------------
async def broadcast_ws(data: dict) -> None:
    """Send a JSON message to all connected WebSocket clients."""
    global WS_CLIENTS
    if not WS_CLIENTS:
        return
    msg = json.dumps(data)
    dead = set()
    async with WS_LOCK:
        clients = set(WS_CLIENTS)
    for ws in clients:
        try:
            await ws.send_text(msg)
        except Exception:
            dead.add(ws)
    if dead:
        async with WS_LOCK:
            WS_CLIENTS -= dead


# ---------------------------------------------------------------------------
# Core analysis loop
# ---------------------------------------------------------------------------
async def analysis_loop(interval_sec: float = 2.0) -> None:
    """
    Main analysis loop:
    1. Collect latest snapshots from all nodes
    2. Update global graph
    3. Update anomaly score history
    4. Check for incident threshold breach (FIX 3: min 2 anomalous nodes)
    5. Run causal analysis on anomalous subgraph
    6. Rank candidates, gate on confidence, dispatch remediation
    7. Mark root cause on graph (FIX 6)
    8. Start counterfactual validator with explicit logging (FIX 7)
    9. Broadcast live update over WebSocket
    """
    global LAST_INCIDENT_TIME, _loop_cycle

    logger.info(f"Analysis loop started (interval={interval_sec}s)")

    while True:
        await asyncio.sleep(interval_sec)
        _loop_cycle += 1

        if POLLER is None:
            continue

        # Step 1: Fetch all latest snapshots
        all_snapshots = POLLER.get_all_latest()

        # Step 2: Update global graph
        for node_id, snapshot in all_snapshots.items():
            if snapshot:
                GRAPH_BUILDER.update_node(node_id, snapshot)

        # Detect cross-node edges
        GRAPH_BUILDER.detect_cross_node_edges(
            {nid: snap for nid, snap in all_snapshots.items() if snap}
        )

        # Step 3: Update score history
        global_graph = GRAPH_BUILDER.graph
        n_graph_nodes = global_graph.number_of_nodes()
        n_graph_edges = global_graph.number_of_edges()

        async with SCORE_HISTORY_LOCK:
            for node_key, node_data in global_graph.nodes(data=True):
                score = node_data.get("anomaly_score", 0.0)
                SCORE_HISTORY[node_key].append(score)

                # Track anomaly onset
                if score >= ANOMALY_SCORE_THRESHOLD:
                    if node_key not in ONSET_TIMES:
                        ONSET_TIMES[node_key] = node_data.get("timestamp", time.time())
                else:
                    # Reset onset if score drops back
                    ONSET_TIMES.pop(node_key, None)

        # ── Predictive Early-Warning check (Step 3b) ─────────────────────────
        # Runs BEFORE incident threshold check so we can flag rising nodes
        # that haven't crossed the threshold yet.
        async with SCORE_HISTORY_LOCK:
            for node_key, node_data in global_graph.nodes(data=True):
                current_score = node_data.get("anomaly_score", 0.0)
                history = list(SCORE_HISTORY[node_key])

                # Only consider nodes below the anomaly threshold
                if current_score >= ANOMALY_SCORE_THRESHOLD:
                    # Node is already anomalous — remove from predicted risk if present
                    if node_key in PREDICTED_RISK_KEYS:
                        old = PREDICTED_RISK_KEYS.pop(node_key)
                        logger.info(
                            f"[EARLY-WARNING] {node_key} ({node_data.get('name','?')}) "
                            f"CROSSED threshold (score={current_score:.3f}) — "
                            f"was PREDICTED_RISK since {now - old['flagged_at']:.0f}s ago "
                            f"slope={old['slope']:.4f}"
                        )
                    GRAPH_BUILDER.set_node_predicted_risk(node_key, False)
                    continue

                if len(history) < EARLY_WARNING_WINDOW:
                    continue

                window = history[-EARLY_WARNING_WINDOW:]
                slope = compute_slope(window)

                if slope >= EARLY_WARNING_MIN_SLOPE:
                    # Estimate time-to-threshold at current slope
                    gap = ANOMALY_SCORE_THRESHOLD - current_score
                    eta_samples = gap / slope if slope > 0 else float("inf")
                    eta_sec = eta_samples * 2.0  # 2s collection interval

                    if eta_sec <= EARLY_WARNING_HORIZON_SEC:
                        if node_key not in PREDICTED_RISK_KEYS:
                            # Newly flagged
                            PREDICTED_RISK_KEYS[node_key] = {
                                "slope": slope,
                                "eta_sec": eta_sec,
                                "flagged_at": now,
                                "score_at_flag": current_score,
                            }
                            GRAPH_BUILDER.set_node_predicted_risk(node_key, True)
                            logger.warning(
                                f"[EARLY-WARNING] PREDICTED_RISK: {node_key} "
                                f"({node_data.get('name','?')}) "
                                f"score={current_score:.3f} slope={slope:.4f}/sample "
                                f"ETA={eta_sec:.1f}s to threshold={ANOMALY_SCORE_THRESHOLD}"
                            )
                        else:
                            # Update ETA
                            PREDICTED_RISK_KEYS[node_key]["slope"] = slope
                            PREDICTED_RISK_KEYS[node_key]["eta_sec"] = eta_sec
                    else:
                        # Slope exists but ETA is too far — clear prediction if set
                        if node_key in PREDICTED_RISK_KEYS:
                            PREDICTED_RISK_KEYS.pop(node_key)
                            GRAPH_BUILDER.set_node_predicted_risk(node_key, False)
                else:
                    # Slope dropped — clear prediction
                    if node_key in PREDICTED_RISK_KEYS:
                        PREDICTED_RISK_KEYS.pop(node_key)
                        GRAPH_BUILDER.set_node_predicted_risk(node_key, False)

        # Step 4: Check for incident threshold
        anomalous_keys = [
            (k, d) for k, d in global_graph.nodes(data=True)
            if d.get("anomaly_score", 0.0) >= ANOMALY_SCORE_THRESHOLD
        ]

        # --- FIX 3 debug logging: print graph stats every 10 cycles ---
        if _loop_cycle % 10 == 1:
            logger.info(
                f"[AnalysisLoop cycle={_loop_cycle}] "
                f"global_nodes={n_graph_nodes} global_edges={n_graph_edges} "
                f"anomalous={len(anomalous_keys)} "
                f"(threshold={ANOMALY_SCORE_THRESHOLD}, "
                f"min_for_incident={MIN_ANOMALOUS_FOR_INCIDENT}) "
                f"cooldown_remaining={max(0, INCIDENT_COOLDOWN_SEC - (time.time() - LAST_INCIDENT_TIME)):.0f}s"
            )
        elif len(anomalous_keys) > 0:
            logger.debug(
                f"[AnalysisLoop] {len(anomalous_keys)} anomalous nodes "
                f"(need {MIN_ANOMALOUS_FOR_INCIDENT} for incident)"
            )

        now = time.time()
        # FIX 3: Require at least MIN_ANOMALOUS_FOR_INCIDENT distinct anomalous nodes
        # before creating an incident. Previously this was >= 1, which fired on any
        # single anomalous process making causal inference and "naive vs causal"
        # comparison meaningless.
        should_analyze = (
            len(anomalous_keys) >= MIN_ANOMALOUS_FOR_INCIDENT
            and (now - LAST_INCIDENT_TIME) > INCIDENT_COOLDOWN_SEC
        )

        causal_result = None
        if should_analyze:
            LAST_INCIDENT_TIME = now

            # Build anomaly entry list
            anomaly_entries = [
                AnomalyEntry(
                    node_key=k,
                    pid=d.get("pid", 0),
                    name=d.get("name", ""),
                    node_id=d.get("node_id", ""),
                    anomaly_score=d.get("anomaly_score", 0.0),
                    feature_importances=d.get("feature_importances", {}),
                )
                for k, d in anomalous_keys
            ]
            incident = INCIDENT_STORE.create(anomaly_entries)
            logger.warning(
                f"[INCIDENT {incident.incident_id}] Detected: "
                f"{len(anomaly_entries)} anomalous processes — "
                + ", ".join(f"{e.name}({e.node_key}) score={e.anomaly_score:.3f}" for e in anomaly_entries)
            )

            # Step 5: Causal analysis
            async with SCORE_HISTORY_LOCK:
                # Focus on anomalous nodes + their neighbors
                subgraph = GRAPH_BUILDER.get_anomalous_subgraph(ANOMALY_SCORE_THRESHOLD)
                relevant_keys = set(subgraph.nodes)
                history_slice = {
                    k: list(SCORE_HISTORY[k])
                    for k in relevant_keys
                    if len(SCORE_HISTORY[k]) >= 10  # need at least 10 data points
                }

            logger.info(
                f"[INCIDENT {incident.incident_id}] Causal analysis: "
                f"subgraph={subgraph.number_of_nodes()}nodes/{subgraph.number_of_edges()}edges "
                f"history_keys_with_enough_data={len(history_slice)}"
            )

            if CAUSAL_ENGINE and len(history_slice) >= 2:
                causal_result = CAUSAL_ENGINE.analyze(history_slice)
                n_consensus = len(causal_result.get("consensus_edges", []))
                logger.info(
                    f"[INCIDENT {incident.incident_id}] Causal engine output: "
                    f"{n_consensus} consensus edges, "
                    f"pc_edges={len(causal_result.get('pc_result', {}).get('edges', []))} "
                    f"granger_edges={len(causal_result.get('granger_result', {}).get('edges', []))}"
                )

                # Apply causal inference edges to the global graph
                GRAPH_BUILDER.add_causal_edges(causal_result.get("consensus_edges", []))

                # Step 6: Rank candidates and dispatch
                if RANKER and DISPATCHER:
                    candidates = RANKER.rank(
                        global_graph=global_graph,
                        causal_edges=causal_result.get("consensus_edges", []),
                        anomaly_onset_times=ONSET_TIMES.copy(),
                    )

                    if candidates:
                        top = candidates[0]
                        logger.info(
                            f"[INCIDENT {incident.incident_id}] Top candidate: "
                            f"{top.name} ({top.node_key}) "
                            f"score={top.anomaly_score:.3f} "
                            f"confidence={top.consensus_confidence:.3f} "
                            f"out_degree={top.causal_out_degree}"
                        )

                        # Update incident with PC/Granger agreement
                        pc_agreed = any(
                            e["pc_agreed"] and e["src"] == top.node_key
                            for e in causal_result.get("consensus_edges", [])
                        )
                        granger_agreed = any(
                            e["granger_agreed"] and e["src"] == top.node_key
                            for e in causal_result.get("consensus_edges", [])
                        )
                        incident.pc_agreed = pc_agreed
                        incident.granger_agreed = granger_agreed

                        # Gate on confidence + dispatch
                        DISPATCHER.dispatch(incident, top)
                        INCIDENT_STORE.update(incident)

                        # FIX 6: Mark root cause on graph node so frontend can color it purple
                        if incident.root_cause_key:
                            GRAPH_BUILDER.mark_root_cause(incident.root_cause_key)
                            logger.info(
                                f"[FIX6] Root cause marked on graph: {incident.root_cause_key} "
                                f"(confidence={incident.confidence:.3f})"
                            )

                        # Step 7: Start counterfactual validation in background — FIX 7 logging
                        if (
                            incident.action_taken not in ("none", "recommendation_only")
                            and VALIDATOR
                        ):
                            logger.info(
                                f"[FIX7-VALIDATOR] Launching validator for incident "
                                f"{incident.incident_id}: watching {len(incident.predicted_victims)} "
                                f"predicted victims for {incident.validation_window_sec:.0f}s"
                            )
                            asyncio.create_task(
                                VALIDATOR.validate(
                                    incident,
                                    get_current_scores=lambda k: float(
                                        global_graph.nodes[k].get("anomaly_score", 0.0)
                                        if k in global_graph.nodes else 0.0
                                    ),
                                )
                            )
                        else:
                            skip_reason = (
                                f"action_taken='{incident.action_taken}' (below HIGH_THRESHOLD)"
                                if incident.action_taken in ("none", "recommendation_only")
                                else "VALIDATOR not initialized"
                            )
                            logger.info(
                                f"[FIX7-VALIDATOR] Skipping validator for incident "
                                f"{incident.incident_id}: {skip_reason}"
                            )
                            if incident.validation_outcome == ValidationOutcome.PENDING:
                                incident.validation_outcome = ValidationOutcome.SUCCESS
                            incident.resolved_at = now
                            INCIDENT_STORE.update(incident)

                    else:
                        incident.status = IncidentStatus.NO_ACTION
                        incident.resolved_at = now
                        if incident.validation_outcome == ValidationOutcome.PENDING:
                            incident.validation_outcome = ValidationOutcome.SUCCESS
                        INCIDENT_STORE.update(incident)
                        logger.info(
                            f"[INCIDENT {incident.incident_id}] No ranked candidates "
                            "(all anomalous nodes have zero causal out-degree)"
                        )
            else:
                incident.status = IncidentStatus.NO_ACTION
                incident.resolved_at = now
                if incident.validation_outcome == ValidationOutcome.PENDING:
                    incident.validation_outcome = ValidationOutcome.SUCCESS
                if CAUSAL_ENGINE is None:
                    incident.action_taken = "no_causal_engine"
                    logger.warning(
                        f"[INCIDENT {incident.incident_id}] No causal engine — skipping analysis"
                    )
                else:
                    incident.action_taken = "insufficient_history"
                    logger.info(
                        f"[INCIDENT {incident.incident_id}] Insufficient history: "
                        f"{len(history_slice)} keys have >=10 samples (need >=2)"
                    )
                INCIDENT_STORE.update(incident)

        # Automatically resolve active incidents if anomalies cleared
        if not anomalous_keys:
            for inc in INCIDENT_STORE.get_active():
                inc.status = IncidentStatus.RESOLVED
                inc.resolved_at = now
                if inc.validation_outcome == ValidationOutcome.PENDING:
                    inc.validation_outcome = ValidationOutcome.SUCCESS
                INCIDENT_STORE.update(inc)

        # Clear root cause when no active incidents remain
        active = INCIDENT_STORE.get_active()
        if not active and GRAPH_BUILDER._current_root_cause is not None:
            GRAPH_BUILDER.clear_root_cause()

        # Step 9: Broadcast live update via WebSocket
        await broadcast_ws({
            "type": "live_update",
            "timestamp": now,
            "graph": GRAPH_BUILDER.to_dict(),
            "active_incidents": len(INCIDENT_STORE.get_active()),
            "anomalous_count": len(anomalous_keys),
            "predicted_risk_count": len(PREDICTED_RISK_KEYS),
            "causal_result": causal_result,
            "poller_status": POLLER.status() if POLLER else [],
        })


# ---------------------------------------------------------------------------
# API Endpoints
# ---------------------------------------------------------------------------
@app.get("/health")
def health():
    return {
        "status": "ok",
        "uptime_sec": round(time.time() - START_TIME, 1),
        "nodes": POLLER.status() if POLLER else [],
        "graph_nodes": GRAPH_BUILDER.graph.number_of_nodes(),
        "graph_edges": GRAPH_BUILDER.graph.number_of_edges(),
        "incidents_total": len(INCIDENT_STORE.all()),
        "incidents_active": len(INCIDENT_STORE.get_active()),
        "current_root_cause": GRAPH_BUILDER._current_root_cause,
        "min_anomalous_for_incident": MIN_ANOMALOUS_FOR_INCIDENT,
        "anomaly_threshold": ANOMALY_SCORE_THRESHOLD,
    }


@app.get("/graph")
def get_graph():
    """Current global causal graph with anomaly scores."""
    return GRAPH_BUILDER.to_dict()


@app.get("/incidents")
def get_incidents():
    """History of all incidents with outcomes."""
    return INCIDENT_STORE.to_dict()


@app.get("/early_warning")
def get_early_warning():
    """Current PREDICTED_RISK nodes — rising trajectory toward anomaly threshold."""
    return {
        "predicted_risk_nodes": [
            {
                "node_key": k,
                **v,
                "seconds_since_flagged": round(time.time() - v["flagged_at"], 1),
            }
            for k, v in PREDICTED_RISK_KEYS.items()
        ],
        "count": len(PREDICTED_RISK_KEYS),
        "config": {
            "window_samples": EARLY_WARNING_WINDOW,
            "min_slope_per_sample": EARLY_WARNING_MIN_SLOPE,
            "horizon_sec": EARLY_WARNING_HORIZON_SEC,
            "anomaly_threshold": ANOMALY_SCORE_THRESHOLD,
        },
    }


@app.websocket("/live")
async def websocket_endpoint(websocket: WebSocket):
    """WebSocket stream of live updates for the dashboard."""
    await websocket.accept()
    async with WS_LOCK:
        WS_CLIENTS.add(websocket)
    logger.info(f"WebSocket client connected ({len(WS_CLIENTS)} total)")
    try:
        # Send current state immediately on connect
        await websocket.send_json({
            "type": "initial_state",
            "graph": GRAPH_BUILDER.to_dict(),
            "incidents": INCIDENT_STORE.to_dict(),
        })
        # Keep connection alive
        while True:
            try:
                await asyncio.wait_for(websocket.receive_text(), timeout=30.0)
            except asyncio.TimeoutError:
                await websocket.send_json({"type": "ping"})
    except WebSocketDisconnect:
        pass
    finally:
        async with WS_LOCK:
            WS_CLIENTS.discard(websocket)
        logger.info(f"WebSocket client disconnected ({len(WS_CLIENTS)} remaining)")


# ---------------------------------------------------------------------------
# Startup / Main
# ---------------------------------------------------------------------------
@app.on_event("startup")
async def startup_event():
    """Start the analysis loop as a background task."""
    interval = CONFIG.get("analysis_interval_sec", 2.0)
    asyncio.create_task(analysis_loop(interval_sec=interval))
    if POLLER:
        asyncio.create_task(POLLER.run())
    logger.info("Aggregator analysis loop and poller started.")


def load_config(path: str) -> dict:
    for env_path in [Path(".env"), Path(__file__).parent.parent / ".env"]:
        if env_path.exists():
            with open(env_path) as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        os.environ.setdefault(k.strip(), v.strip().strip("'\""))
            break

    config = {}
    if Path(path).exists():
        with open(path) as f:
            config = yaml.safe_load(f) or {}

    # Override node list from environment variables if present
    env_nodes = []
    for i in (1, 2, 3):
        nid = os.environ.get(f"NODE{i}_ID")
        nhost = os.environ.get(f"NODE{i}_HOST")
        nport = os.environ.get(f"NODE{i}_PORT", "8000")
        if nid and nhost:
            env_nodes.append({"node_id": nid, "url": f"http://{nhost}:{nport}"})

    if env_nodes:
        config["nodes"] = env_nodes

    return config


def main() -> None:
    global CAUSAL_ENGINE, RANKER, DISPATCHER, VALIDATOR, POLLER, CONFIG
    global ANOMALY_SCORE_THRESHOLD, INCIDENT_COOLDOWN_SEC, MIN_ANOMALOUS_FOR_INCIDENT

    parser = argparse.ArgumentParser(description="Causal Self-Healing OS — Aggregator")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--dry-run", action="store_true", help="Log remediations without executing")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=9000)
    args = parser.parse_args()

    if Path(args.config).exists():
        CONFIG = load_config(args.config)
    else:
        logger.warning(f"{args.config} not found — using defaults")
        CONFIG = {}

    ANOMALY_SCORE_THRESHOLD = CONFIG.get("anomaly_threshold", 0.5)
    INCIDENT_COOLDOWN_SEC = CONFIG.get("incident_cooldown_sec", INCIDENT_COOLDOWN_SEC)
    MIN_ANOMALOUS_FOR_INCIDENT = CONFIG.get("min_anomalous_for_incident", MIN_ANOMALOUS_FOR_INCIDENT)

    # Build node URL map
    nodes = CONFIG.get("nodes", [])
    node_urls = {n["node_id"]: n["url"] for n in nodes}

    # Initialize components
    POLLER = NodePoller(
        nodes=nodes,
        poll_interval_sec=CONFIG.get("poll_interval_sec", 1.5),
        http_timeout_sec=CONFIG.get("http_timeout_sec", 5.0),
    )

    CAUSAL_ENGINE = CausalEngine(
        alpha=CONFIG.get("causal_alpha", 0.05),
        max_granger_lag=CONFIG.get("max_granger_lag", 4),
        min_samples=CONFIG.get("min_samples", 20),
    )

    RANKER = RootCauseRanker(
        anomaly_threshold=ANOMALY_SCORE_THRESHOLD,
    )

    DISPATCHER = RemediationDispatcher(
        node_urls=node_urls,
        dry_run=args.dry_run or CONFIG.get("dry_run", False),
    )

    VALIDATOR = CounterfactualValidator(
        graph_builder=GRAPH_BUILDER,
        check_interval_sec=CONFIG.get("validation_check_interval_sec", 5.0),
    )

    host = args.host or CONFIG.get("host", "0.0.0.0")
    port = args.port or CONFIG.get("port", 9000)

    logger.info(f"Aggregator starting on {host}:{port}")
    logger.info(f"Registered nodes: {[n['node_id'] for n in nodes]}")
    logger.info(f"Dry run: {args.dry_run or CONFIG.get('dry_run', False)}")
    logger.info(
        f"Incident detection config: threshold={ANOMALY_SCORE_THRESHOLD}, "
        f"min_anomalous={MIN_ANOMALOUS_FOR_INCIDENT}, "
        f"cooldown={INCIDENT_COOLDOWN_SEC}s"
    )

    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
