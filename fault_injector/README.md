# Fault Injector

Injects 5 distinct failure archetypes with documented ground-truth causal signatures.
Used to test the causal engine at every build stage.

---

## Quick Reference

```bash
# List all archetypes
python inject.py --list

# Inject memory leak for 2 minutes
python inject.py --archetype memory_leak --duration-sec 120

# Inject futex storm with 8 contending workers
python inject.py --archetype futex_storm --duration-sec 60 --workers 8

# Inject fd exhaustion
python inject.py --archetype fd_exhaustion --duration-sec 90

# Inject network partition (requires sudo for iptables)
sudo python inject.py --archetype network_partition --target-ip 192.168.1.11 --duration-sec 30

# Inject cascading OOM in safe mode (stops at 80% RAM)
python inject.py --archetype cascading_oom --duration-sec 60
```

---

## Archetypes

| # | Archetype | Root Cause Signal | Expected Victims | Cascade Delay |
|---|-----------|------------------|-----------------|--------------|
| 1 | `memory_leak` | VmRSS growth > 5 MB/s | None (self-contained) | 0s |
| 2 | `futex_storm` | futex_latency_us spike | Child threads/processes | 2–5s |
| 3 | `fd_exhaustion` | fd_count growth > 50/s | Co-located cgroup siblings | 10–20s |
| 4 | `network_partition` | connect() failures | All cross-partition services | 3–5s |
| 5 | `cascading_oom` | VmRSS → system limit | OOM-killed processes | 15–30s |

---

## Verification Commands

After injecting, observe the fault from the terminal:

```bash
# Watch process memory growth
watch -n0.5 'cat /proc/<pid>/status | grep -E "VmRSS|FDSize|Threads"'

# Watch fd count
watch -n0.5 'ls /proc/<pid>/fd | wc -l'

# Monitor OOM events
sudo dmesg -w | grep -E 'oom|OOM|Killed process'

# Watch network errors
watch -n1 'ss -s | head -5'
```

---

## Automated Scoring

After fault injection + waiting for the aggregator to detect the incident:

```bash
# Score causal diagnosis accuracy
python score_diagnosis.py --archetype memory_leak --aggregator-url http://localhost:9000

# With custom wait time
python score_diagnosis.py --archetype futex_storm --aggregator-url http://localhost:9000 --wait-sec 180
```

Exit code 0 = top-1 root cause correctly identified. Exit code 1 = miss.

---

## Ground Truth

See [`ground_truth.json`](ground_truth.json) for the canonical expected signatures
used by the scoring harness.

Each archetype documents:
- `root_cause.process_pattern` — process name pattern of the root cause
- `root_cause.signal` — human-readable description of the primary signal
- `expected_victims` — list of victim process name patterns
- `causal_signature.pc_expected_edges` — what PC algorithm should find
- `causal_signature.granger_expected_direction` — temporal causality direction
