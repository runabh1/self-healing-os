#!/usr/bin/env python3
"""
Fault Injector — CLI entry point for all 5 fault archetypes.

Usage:
    python inject.py --archetype memory_leak --duration-sec 120
    python inject.py --archetype futex_storm --duration-sec 60 --workers 4
    python inject.py --archetype fd_exhaustion --duration-sec 90
    python inject.py --archetype network_partition --target-ip 192.168.1.10 --duration-sec 30
    python inject.py --archetype cascading_oom --duration-sec 60

Each archetype prints:
  - The PID(s) it spawns (root cause process)
  - Expected victim patterns
  - Recommended verification commands
"""

import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path

# Ensure archetypes package is importable
sys.path.insert(0, str(Path(__file__).parent))

from archetypes.memory_leak import MemoryLeakFault
from archetypes.futex_storm import FutexStormFault
from archetypes.fd_exhaustion import FdExhaustionFault
from archetypes.network_partition import NetworkPartitionFault
from archetypes.cascading_oom import CascadingOomFault

GROUND_TRUTH_PATH = Path(__file__).parent / "ground_truth.json"

ARCHETYPES = {
    "memory_leak": MemoryLeakFault,
    "futex_storm": FutexStormFault,
    "fd_exhaustion": FdExhaustionFault,
    "network_partition": NetworkPartitionFault,
    "cascading_oom": CascadingOomFault,
}

ANSI = {
    "red": "\033[91m",
    "yellow": "\033[93m",
    "green": "\033[92m",
    "cyan": "\033[96m",
    "bold": "\033[1m",
    "reset": "\033[0m",
}


def color(text: str, *codes: str) -> str:
    if sys.stdout.isatty():
        return "".join(ANSI[c] for c in codes) + text + ANSI["reset"]
    return text


def print_header(archetype: str, gt: dict) -> None:
    arch_gt = gt["archetypes"][archetype]
    print()
    print(color("=" * 70, "bold"))
    print(color(f"  FAULT INJECTOR — {archetype.upper().replace('_', ' ')}", "bold", "cyan"))
    print(color("=" * 70, "bold"))
    print(f"\n  {color('Description:', 'bold')} {arch_gt['description']}")
    print(f"\n  {color('Root Cause Signal:', 'bold')}")
    print(f"    Process : {arch_gt['root_cause']['process_pattern']}")
    print(f"    Signal  : {arch_gt['root_cause']['signal']}")
    print(f"    Features: {', '.join(arch_gt['root_cause']['expected_anomaly_features'])}")
    print(f"\n  {color('Expected Victims:', 'bold')}")
    if arch_gt["expected_victims"]:
        for v in arch_gt["expected_victims"]:
            print(f"    - {v}")
    else:
        print("    (none — self-contained fault)")
    print(f"\n  {color('Cascade Delay:', 'bold')} {arch_gt['cascade_delay_seconds']}s")
    print(f"  {color('Validation Window:', 'bold')} {arch_gt['validation_window_seconds']}s after remediation")
    print(f"\n  {color('Note:', 'bold')} {arch_gt['notes']}")
    print(color("=" * 70, "bold"))
    print()


def print_verify_commands(archetype: str, pids: list[int]) -> None:
    print(color("\n  [VERIFY] Recommended observation commands:", "yellow", "bold"))
    for pid in pids:
        print(f"    watch -n1 'cat /proc/{pid}/status | grep -E \"VmRSS|FDSize|Threads\"'")
    print(f"    cat /proc/{pids[0]}/fdinfo | wc -l   # fd count")
    print(f"    sudo dmesg -w | grep -E 'oom|OOM|Killed'  # OOM events")
    print(f"    ss -tp | grep {pids[0]}  # open sockets")
    print()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Causal Self-Healing OS — Fault Injector",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--archetype",
        required=True,
        choices=list(ARCHETYPES.keys()),
        help="Fault archetype to inject",
    )
    parser.add_argument(
        "--duration-sec",
        type=int,
        default=120,
        help="How long to run the fault (seconds). Default: 120",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Number of worker threads/processes for futex_storm / cascading_oom. Default: 4",
    )
    parser.add_argument(
        "--target-ip",
        default=None,
        help="Target IP for network_partition archetype",
    )
    parser.add_argument(
        "--target-port",
        type=int,
        default=None,
        help="Target port for network_partition archetype (default: all ports)",
    )
    parser.add_argument(
        "--growth-rate-mb",
        type=float,
        default=10.0,
        help="MB per second to allocate for memory_leak / cascading_oom. Default: 10",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List all archetypes with descriptions",
    )
    args = parser.parse_args()

    with open(GROUND_TRUTH_PATH) as f:
        ground_truth = json.load(f)

    if args.list:
        print(color("\nAvailable Fault Archetypes:\n", "bold"))
        for name, info in ground_truth["archetypes"].items():
            print(f"  {color(name, 'cyan')}: {info['description']}")
        print()
        return

    print_header(args.archetype, ground_truth)

    # Build kwargs for the archetype
    kwargs = {
        "duration_sec": args.duration_sec,
        "workers": args.workers,
        "growth_rate_mb": args.growth_rate_mb,
    }
    if args.target_ip:
        kwargs["target_ip"] = args.target_ip
    if args.target_port:
        kwargs["target_port"] = args.target_port

    FaultClass = ARCHETYPES[args.archetype]
    fault = FaultClass(**kwargs)

    print(color(f"  [START] Injecting '{args.archetype}' for {args.duration_sec}s ...", "green", "bold"))
    print(f"  Press Ctrl+C to stop early (cleanup will run automatically)\n")

    pids = []

    def handle_sigint(sig, frame):
        print(color("\n  [STOP] Caught Ctrl+C — cleaning up ...", "yellow"))
        fault.cleanup()
        sys.exit(0)

    signal.signal(signal.SIGINT, handle_sigint)

    try:
        pids = fault.run()
        print(color(f"\n  [PID] Root cause process(es): {pids}", "cyan", "bold"))
        print_verify_commands(args.archetype, pids if pids else [os.getpid()])

        end_time = time.time() + args.duration_sec
        while time.time() < end_time:
            remaining = int(end_time - time.time())
            print(
                f"\r  {color('Running...', 'green')} {remaining:4d}s remaining  "
                f"| PID(s): {pids}",
                end="",
                flush=True,
            )
            time.sleep(1)
        print()

    finally:
        print(color("\n  [CLEANUP] Stopping fault injection ...", "yellow"))
        fault.cleanup()
        print(color("  [DONE] Fault injection complete.\n", "green", "bold"))


if __name__ == "__main__":
    main()
