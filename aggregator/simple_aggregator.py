#!/usr/bin/env python3
"""
Simple Aggregator — Polls the 3 node agents, merges their data,
serves /graph, /incidents, /health, and WebSocket /live.
No heavy ML deps required.
"""
from __future__ import annotations
import asyncio, json, logging, time
from collections import defaultdict, deque
from typing import Any

import httpx, uvicorn, yaml
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("aggregator")

# ── Config ─────────────────────────────────────────────────────────────────
NODE_URLS = [
    "http://127.0.0.1:18000",   # node1 — local simulator
    "http://127.0.0.1:18001",   # node2 — local simulator
    "http://127.0.0.1:18002",   # node3 — local simulator
]
POLL_INTERVAL = 2.0   # seconds

# ── State ──────────────────────────────────────────────────────────────────
_global_graph: dict = {"nodes": [], "edges": [], "timestamp": 0}
_incidents: list[dict] = []
_stats: dict = {"total_unnecessary_restarts_avoided": 0}
_node_health: dict[str, dict] = {}
_ws_clients: list[WebSocket] = []
_incident_counter = 0

# ── FastAPI ────────────────────────────────────────────────────────────────
app = FastAPI(title="Causal Self-Healing Aggregator", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.get("/health")
def health():
    return {
        "status": "ok",
        "nodes": _node_health,
        "node_count": len(_node_health),
        "graph_nodes": len(_global_graph["nodes"]),
        "graph_edges": len(_global_graph["edges"]),
        "active_incidents": sum(1 for i in _incidents if i.get("status") == "active"),
        "timestamp": time.time(),
    }


@app.get("/graph")
def graph():
    return _global_graph


@app.get("/incidents")
def incidents():
    active = sum(1 for i in _incidents if i.get("status") == "active")
    return {
        "incidents": _incidents[-50:],   # last 50
        "stats": {**_stats, "active_incidents": active},
    }


@app.websocket("/live")
async def ws_live(ws: WebSocket):
    await ws.accept()
    _ws_clients.append(ws)
    log.info(f"WS client connected ({len(_ws_clients)} total)")
    # Send initial state immediately
    try:
        await ws.send_json({
            "type": "initial_state",
            "graph": _global_graph,
            "incidents": {"incidents": _incidents[-20:], "stats": _stats},
        })
        while True:
            await asyncio.sleep(30)
            await ws.send_json({"type": "ping"})
    except WebSocketDisconnect:
        pass
    finally:
        _ws_clients.remove(ws)
        log.info(f"WS client disconnected ({len(_ws_clients)} total)")


# ── Polling loop ───────────────────────────────────────────────────────────
def _score_color(score: float) -> str:
    if score >= 0.7: return "#ef4444"
    if score >= 0.4: return "#f59e0b"
    return "#22c55e"


async def poll_nodes():
    global _global_graph, _incidents, _stats, _incident_counter
    async with httpx.AsyncClient(timeout=4.0) as client:
        while True:
            all_nodes: list[dict] = []
            all_edges: list[dict] = []
            node_id_offset = 0

            for url in NODE_URLS:
                try:
                    r = await client.get(f"{url}/metrics")
                    data = r.json()
                    node_id = data.get("node_id", url)
                    procs: list[dict] = data.get("processes", [])

                    # Health
                    h = await client.get(f"{url}/health")
                    _node_health[node_id] = h.json()

                    # Add processes as graph nodes
                    for p in procs[:60]:   # cap at 60 per node to keep graph clean
                        score = p.get("anomaly_score", 0.0)
                        all_nodes.append({
                            "id": f"{node_id}:{p['pid']}",
                            "pid": p["pid"],
                            "name": p["name"],
                            "node_id": node_id,
                            "anomaly_score": score,
                            "is_anomalous": p.get("is_anomalous", False),
                            "rss_bytes": p.get("rss_bytes", 0),
                            "cpu_pct": p.get("cpu_pct", 0.0),
                            "fd_count": p.get("fd_count", 0),
                            "memory_growth_rate": p.get("memory_growth_rate", 0.0),
                            "color": _score_color(score),
                            "timestamp": p.get("timestamp", time.time()),
                        })

                    # Add graph edges from the local graph
                    g = data.get("graph", {})
                    for edge in g.get("edges", []):
                        all_edges.append({
                            "source": f"{node_id}:{edge['src']}",
                            "target": f"{node_id}:{edge['dst']}",
                            "edge_type": edge.get("edge_type", "unknown"),
                            "weight": edge.get("weight", 1.0),
                        })

                    # Detect anomalous processes → create incidents
                    anomalous = [p for p in procs if p.get("is_anomalous")]
                    for p in anomalous[:3]:   # cap incidents per node
                        # Check if we already have an open incident for this pid
                        existing = next(
                            (i for i in _incidents
                             if i["pid"] == p["pid"] and i["node_id"] == node_id
                             and i["status"] == "active"),
                            None
                        )
                        if not existing:
                            _incident_counter += 1
                            _incidents.append({
                                "id": f"INC-{_incident_counter:04d}",
                                "pid": p["pid"],
                                "name": p["name"],
                                "node_id": node_id,
                                "anomaly_score": p["anomaly_score"],
                                "status": "active",
                                "action": "monitoring",
                                "reason": f"Anomaly score {p['anomaly_score']:.2f} above threshold",
                                "feature_importances": p.get("feature_importances", {}),
                                "started_at": time.time(),
                                "root_cause_confidence": min(p["anomaly_score"] * 1.2, 0.99),
                            })

                    # Auto-resolve old incidents
                    anomalous_pids = {p["pid"] for p in anomalous}
                    for incident in _incidents:
                        if (incident["node_id"] == node_id
                                and incident["status"] == "active"
                                and incident["pid"] not in anomalous_pids
                                and time.time() - incident["started_at"] > 15):
                            incident["status"] = "resolved"
                            incident["resolved_at"] = time.time()
                            # Only count as an "unnecessary restart avoided" if an action
                            # had been taken for this incident (not just monitoring/recommendation).
                            if incident.get("action") not in (None, "monitoring", "none", "recommendation_only"):
                                _stats["total_unnecessary_restarts_avoided"] += 1

                except Exception as e:
                    log.warning(f"Failed to poll {url}: {e}")

            # Merge into global graph
            _global_graph = {
                "nodes": all_nodes,
                "edges": all_edges,
                "timestamp": time.time(),
                "node_count": len(NODE_URLS),
            }

            # Broadcast live update to all WS clients
            active_incidents = sum(1 for i in _incidents if i.get("status") == "active")
            update_msg = {
                "type": "live_update",
                "graph": _global_graph,
                "active_incidents": active_incidents,
                "timestamp": time.time(),
            }
            dead = []
            for ws in _ws_clients:
                try:
                    await ws.send_json(update_msg)
                except Exception:
                    dead.append(ws)
            for ws in dead:
                if ws in _ws_clients:
                    _ws_clients.remove(ws)

            await asyncio.sleep(POLL_INTERVAL)


@app.on_event("startup")
async def startup():
    asyncio.create_task(poll_nodes())
    log.info(f"Aggregator started — polling {len(NODE_URLS)} nodes every {POLL_INTERVAL}s")


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=9000, log_level="warning")
