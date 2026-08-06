# Causal Root-Cause Self-Healing System for Linux Services

> **Hackathon Track**: AI Usage @ OS & Kernel Level — Self-Healing OS

A live, multi-node system that monitors Linux services at the OS/kernel level, detects anomalies, infers the **true root cause** when multiple services degrade simultaneously, and auto-remediates only the root cause — validating recovery against a causal prediction.

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│  VM Node 1                    VM Node 2                          │
│  ┌─────────────────┐         ┌─────────────────┐                │
│  │  Node Agent     │◄───────►│  Node Agent     │                │
│  │  eBPF/proc      │         │  eBPF/proc      │                │
│  │  Isolation F.   │         │  Isolation F.   │                │
│  │  FastAPI :8000  │         │  FastAPI :8000  │                │
│  └────────┬────────┘         └────────┬────────┘                │
└───────────│──────────────────────────│─────────────────────────┘
            │ GET /metrics              │
            ▼                          ▼
    ┌──────────────────────────────────────────────────┐
    │  Aggregator (central host)                       │
    │  networkx global graph                           │
    │  PC-algorithm + Granger causality (dual method)  │
    │  Confidence-gated remediation dispatch           │
    │  Counterfactual validator + edge-weight decay    │
    │  FastAPI :9000                                   │
    └──────────────────────┬───────────────────────────┘
                           │
    ┌──────────────────────▼───────────────────────────┐
    │  Dashboard (Flask + d3.js :5000)                 │
    │  Live force-directed causal graph                │
    │  Incident timeline + explainability panel        │
    │  Naive vs Causal toggle                          │
    └──────────────────────────────────────────────────┘
```

---

## Prerequisites

### On Each VM Node (Ubuntu 22.04+ recommended)
```bash
# Python 3.10+
sudo apt update && sudo apt install -y python3.10 python3.10-venv python3-pip

# eBPF tools (optional, system falls back to /proc if unavailable)
sudo apt install -y bpftrace bpfcc-tools python3-bpfcc linux-headers-$(uname -r)

# Verify eBPF works
sudo bpftrace -e 'BEGIN { printf("bpf ok\n"); exit(); }'
```

### On Aggregator / Dashboard Host (Linux or WSL2)
```bash
sudo apt install -y python3.10 python3.10-venv python3-pip
```

---

## Quick Start

### 1. Start Node Agents (on each VM)
```bash
cd node_agent
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Collect baseline first (10 min quiet state), then start agent
python agent.py --config config.yaml
```

### 2. Start Aggregator (on central host)
```bash
cd aggregator
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Edit config.yaml to add node IPs
python main.py --config config.yaml
```

### 3. Start Dashboard
```bash
cd dashboard
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python app.py
# Open http://localhost:5000
```

### 4. Inject a Fault
```bash
cd fault_injector
# See available archetypes
python inject.py --help

# Example: inject memory leak for 120 seconds
python inject.py --archetype memory_leak --duration-sec 120

# Example: inject futex storm
python inject.py --archetype futex_storm --duration-sec 60
```

---

## Module Directory

| Directory | Purpose |
|-----------|---------|
| `fault_injector/` | 5 fault archetypes with documented ground truth |
| `node_agent/` | eBPF/proc collector + Isolation Forest + FastAPI |
| `aggregator/` | Multi-node poller + causal engine + remediation |
| `dashboard/` | d3.js live graph + incident timeline |

---

## Fault Archetypes

| # | Archetype | Root Cause | Expected Victims |
|---|-----------|-----------|-----------------|
| 1 | `memory_leak` | Leaking process itself | OOM-adjacent processes (if prolonged) |
| 2 | `futex_storm` | Lock-holder thread / parent process | All dependent child processes |
| 3 | `fd_exhaustion` | FD-leaking process | Services sharing same cgroup/socket namespace |
| 4 | `network_partition` | iptables rule injector process | All services on both sides of partition |
| 5 | `cascading_oom` | Memory aggressor | Processes OOM-killed by kernel |

---

## Causal Engine Design

The system runs **two independent causal discovery methods in parallel**:

1. **PC Algorithm** (`causal-learn`): discovers the causal DAG skeleton from time-series anomaly scores using conditional independence tests
2. **Granger Causality** (`statsmodels`): tests whether process A's anomaly score time-lagged by 1–4 steps predicts process B's — i.e., does A "cause" B temporally?

**Consensus rules**:
- Both agree → confidence ≥ 0.7 → **auto-remediate root cause only**
- One agrees → confidence 0.4–0.69 → **log recommendation, no action**
- Neither agrees → confidence < 0.4 → **log uncertainty, no action**

After remediation, the **counterfactual validator** checks whether downstream victims recovered within the predicted time window. Misses decay the edge weight by `w *= 0.9` for future inference.

---

## API Reference

### Node Agent (`:8000`)
| Endpoint | Method | Description |
|----------|--------|-------------|
| `/metrics` | GET | Rolling 60s window of per-process metrics + anomaly scores |
| `/health` | GET | Node status, collector type, baseline status |
| `/remediate` | POST | Trigger `restart`/`throttle`/`rollback` for a service |

### Aggregator (`:9000`)
| Endpoint | Method | Description |
|----------|--------|-------------|
| `/graph` | GET | Global causal graph + current anomaly scores |
| `/incidents` | GET | History of incidents, actions, outcomes |
| `/live` | WS | WebSocket stream of live updates |

---

## Validation Scoring

Run the automated scoring harness against ground truth:
```bash
cd fault_injector
python score_diagnosis.py --archetype memory_leak --aggregator-url http://localhost:9000
```

Outputs precision/recall/F1 for root-cause identification per archetype.
