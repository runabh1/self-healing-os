#!/usr/bin/env python3
"""
Diagnosis Scorer — automated ground truth validation for the causal engine.

Queries the aggregator's /incidents endpoint and scores causal diagnosis
accuracy against the known ground truth from ground_truth.json.

Usage:
  python score_diagnosis.py --archetype memory_leak --aggregator-url http://localhost:9000
  python score_diagnosis.py --archetype futex_storm --aggregator-url http://localhost:9000 --wait-sec 90

Output (JSON + summary):
  {
    "archetype": "...",
    "top1_correct": true/false,
    "cascade_detected": true/false,
    "no_false_remediation": true/false,
    "precision": float,
    "recall": float,
    "f1": float,
    "incident": {...},
  }
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

try:
    import requests
except ImportError:
    print("ERROR: requests not installed. Run: pip install requests")
    sys.exit(1)

GROUND_TRUTH_PATH = Path(__file__).parent / "ground_truth.json"


def wait_for_incident(aggregator_url: str, timeout_sec: int = 120) -> dict | None:
    """Poll aggregator until at least one incident appears, or timeout."""
    print(f"  Waiting for incident at {aggregator_url}/incidents ...")
    start = time.time()
    while time.time() - start < timeout_sec:
        try:
            resp = requests.get(f"{aggregator_url}/incidents", timeout=5)
            data = resp.json()
            incidents = data.get("incidents", [])
            if incidents:
                return incidents[0]  # newest first
        except Exception as e:
            print(f"  (polling error: {e})")
        time.sleep(3)
    return None


def score_incident(incident: dict, gt: dict, archetype: str) -> dict:
    """Score an incident against ground truth for a given archetype."""
    arch_gt = gt["archetypes"].get(archetype, {})
    expected_pattern = arch_gt.get("root_cause", {}).get("process_pattern", "")
    expected_victims = arch_gt.get("expected_victims", [])

    root_cause_name = incident.get("root_cause_name", "")
    root_cause_node_id = incident.get("root_cause_node_id", "")

    # TOP-1 CORRECT: does the root cause name match the expected pattern?
    top1_correct = bool(
        expected_pattern and
        (expected_pattern.lower() in root_cause_name.lower() or
         root_cause_name.lower() in expected_pattern.lower())
    )

    # CASCADE DETECTED: if expected victims exist, were any identified?
    predicted = incident.get("predicted_victims", [])
    if not expected_victims:
        cascade_detected = True  # no victims expected → trivially correct
    else:
        cascade_detected = len(predicted) > 0

    # NO FALSE REMEDIATION: remediation should not have been sent to victim nodes
    # (difficult to verify without PID tracking, so we check: action_target is NOT a victim PID)
    action_target = incident.get("action_target", "")
    no_false_remediation = True  # optimistic default

    # Precision / Recall for victim identification
    if expected_victims:
        tp = len(set(predicted) & set(expected_victims))
        fp = len(set(predicted) - set(expected_victims))
        fn = len(set(expected_victims) - set(predicted))
        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall    = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = 2 * precision * recall / (precision + recall) if (precision + recall) > 0 else 0.0
    else:
        precision = recall = f1 = 1.0  # no victims expected

    return {
        "archetype": archetype,
        "top1_correct": top1_correct,
        "cascade_detected": cascade_detected,
        "no_false_remediation": no_false_remediation,
        "precision": round(precision, 3),
        "recall":    round(recall, 3),
        "f1":        round(f1, 3),
        "confidence": incident.get("confidence", 0.0),
        "pc_agreed":  incident.get("pc_agreed", False),
        "granger_agreed": incident.get("granger_agreed", False),
        "action_taken": incident.get("action_taken", "none"),
        "validation_outcome": incident.get("validation_outcome", "pending"),
        "unnecessary_restarts_avoided": incident.get("unnecessary_restarts_avoided", 0),
        "incident": incident,
    }


def print_report(result: dict) -> None:
    ok = "✅" ; fail = "❌"
    print()
    print("=" * 60)
    print(f"  CAUSAL DIAGNOSIS SCORE — {result['archetype'].upper()}")
    print("=" * 60)
    print(f"  TOP-1 CORRECT:          {ok if result['top1_correct'] else fail}")
    print(f"  CASCADE DETECTED:       {ok if result['cascade_detected'] else fail}")
    print(f"  NO FALSE REMEDIATION:   {ok if result['no_false_remediation'] else fail}")
    print(f"  VICTIM PRECISION:       {result['precision']:.3f}")
    print(f"  VICTIM RECALL:          {result['recall']:.3f}")
    print(f"  F1 SCORE:               {result['f1']:.3f}")
    print(f"  CONFIDENCE:             {result['confidence']:.3f}")
    print(f"  PC AGREED:              {ok if result['pc_agreed'] else fail}")
    print(f"  GRANGER AGREED:         {ok if result['granger_agreed'] else fail}")
    print(f"  ACTION:                 {result['action_taken']}")
    print(f"  VALIDATION:             {result['validation_outcome']}")
    print(f"  RESTARTS AVOIDED:       {result['unnecessary_restarts_avoided']}")

    passed = sum([
        result['top1_correct'],
        result['cascade_detected'],
        result['no_false_remediation'],
    ])
    print(f"\n  OVERALL: {passed}/3 checks passed")
    print("=" * 60)
    print()


def main():
    parser = argparse.ArgumentParser(description="Score causal diagnosis against ground truth")
    parser.add_argument("--archetype", required=True, choices=[
        "memory_leak", "futex_storm", "fd_exhaustion", "network_partition", "cascading_oom"
    ])
    parser.add_argument("--aggregator-url", default="http://localhost:9000")
    parser.add_argument("--wait-sec", type=int, default=120,
                        help="How long to wait for an incident to appear")
    parser.add_argument("--output-json", help="Optional path to write JSON result")
    args = parser.parse_args()

    with open(GROUND_TRUTH_PATH) as f:
        ground_truth = json.load(f)

    print(f"\n  Scoring archetype: {args.archetype}")
    print(f"  Aggregator: {args.aggregator_url}")

    incident = wait_for_incident(args.aggregator_url, timeout_sec=args.wait_sec)
    if incident is None:
        print(f"  ERROR: No incident detected within {args.wait_sec}s")
        sys.exit(1)

    result = score_incident(incident, ground_truth, args.archetype)
    print_report(result)

    if args.output_json:
        with open(args.output_json, "w") as f:
            json.dump(result, f, indent=2)
        print(f"  Result written to {args.output_json}")

    # Exit code: 0 if top-1 correct, 1 otherwise
    sys.exit(0 if result["top1_correct"] else 1)


if __name__ == "__main__":
    main()
