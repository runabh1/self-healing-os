"""
Archetype 4: Network Partition

Injects iptables rules to drop all traffic between this host and a target IP,
simulating a network partition. Manifests as:
  - connect() / send() syscall failures on services talking to the target
  - TCP retransmit storms, then connection timeouts
  - Both sides of the partition show anomaly scores spike simultaneously

Requires: sudo privileges for iptables

Ground Truth:
  root_cause  = THIS process (the iptables injector)
  victims     = all services with active connections to/from target_ip
  cascade_delay = 3-5s (TCP keepalive / retransmit timer)
  out_degree  = N_services_crossing_partition

Cleanup: removes iptables rules automatically on stop (important!)
"""

import os
import subprocess
import threading
import time
from typing import Optional


class NetworkPartitionFault:
    """
    Adds iptables DROP rules for a target IP (and optional port).
    Cleans up rules on exit — always call cleanup() or use as context manager.
    """

    def __init__(
        self,
        duration_sec: int = 30,
        target_ip: Optional[str] = None,
        target_port: Optional[int] = None,
        **kwargs,
    ):
        self.duration_sec = duration_sec
        self.target_ip = target_ip or "127.0.0.1"  # safe default for local demo
        self.target_port = target_port
        self._rules_added: list[list[str]] = []
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _build_rule(self, chain: str, action: str = "-A") -> list[str]:
        """Build the iptables command for INPUT or OUTPUT chain."""
        cmd = ["sudo", "iptables", action, chain, "-s", self.target_ip]
        if self.target_port:
            cmd += ["-p", "tcp", "--dport", str(self.target_port)]
        cmd += ["-j", "DROP"]
        return cmd

    def _add_rules(self) -> bool:
        """Add DROP rules for both INPUT and OUTPUT. Returns True if successful."""
        chains = ["INPUT", "OUTPUT"]
        added = []
        for chain in chains:
            add_cmd = self._build_rule(chain, "-A")
            result = subprocess.run(add_cmd, capture_output=True, text=True)
            if result.returncode != 0:
                print(f"  [WARN] iptables rule for {chain} failed: {result.stderr.strip()}")
                print(f"  [WARN] Ensure you have sudo privileges and iptables is installed.")
                # Don't add to cleanup list if it failed
                continue
            added.append(chain)

        self._rules_added = [c for c in added]
        return len(added) > 0

    def _remove_rules(self) -> None:
        """Remove all added DROP rules."""
        for chain in self._rules_added:
            del_cmd = self._build_rule(chain, "-D")
            subprocess.run(del_cmd, capture_output=True)
        self._rules_added.clear()

    def _hold_loop(self) -> None:
        """Keep partition active until stopped."""
        while not self._stop_event.is_set():
            self._stop_event.wait(timeout=1.0)

    def run(self) -> list[int]:
        """
        Inject partition and start hold loop.
        Returns [pid] — the injector process.
        """
        if not self._add_rules():
            print("  [WARN] Could not add iptables rules. Running in simulation mode.")
            print(f"  [INFO] Would have dropped: {self.target_ip}"
                  + (f":{self.target_port}" if self.target_port else " (all ports)"))
        else:
            print(f"  [OK] Partitioned: traffic to/from {self.target_ip}"
                  + (f":{self.target_port}" if self.target_port else " (all ports)")
                  + " is now DROPPED")

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._hold_loop,
            daemon=True,
            name="network_partition_injector",
        )
        self._thread.start()
        return [os.getpid()]

    def cleanup(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=3)
        self._remove_rules()
        print(f"  [OK] iptables rules removed — partition lifted")

    def __enter__(self):
        self.run()
        return self

    def __exit__(self, *args):
        self.cleanup()
