"""
Incident Store — in-memory history of detected incidents, actions, and outcomes.

Each incident tracks:
  - Detection time + triggering anomalies
  - Root cause candidate (node_key, confidence, method agreement)
  - Action taken (or "dry_run" / "no_action")
  - Counterfactual validation outcome
  - Naive-mode equivalent (how many nodes WOULD have been restarted)

Thread-safe. Serializable to JSON for the dashboard.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Optional


class IncidentStatus(str, Enum):
    DETECTED = "detected"
    REMEDIATING = "remediating"
    VALIDATING = "validating"
    RESOLVED = "resolved"
    CAUSAL_MISS = "causal_miss"
    NO_ACTION = "no_action"
    DRY_RUN = "dry_run"


class ValidationOutcome(str, Enum):
    PENDING = "pending"
    SUCCESS = "success"    # downstream nodes recovered as predicted
    MISS = "miss"          # downstream nodes did NOT recover
    TIMEOUT = "timeout"    # validation window expired without recovery


@dataclass
class AnomalyEntry:
    """A single anomalous process at incident detection time."""
    node_key: str       # "node1::1234"
    pid: int
    name: str
    node_id: str
    anomaly_score: float
    feature_importances: dict[str, float] = field(default_factory=dict)


@dataclass
class Incident:
    """Complete incident record."""
    incident_id: str = field(default_factory=lambda: '?')  # set by IncidentStore
    detected_at: float = field(default_factory=time.time)
    status: IncidentStatus = IncidentStatus.DETECTED

    # All anomalous nodes at detection time
    anomalous_nodes: list[AnomalyEntry] = field(default_factory=list)

    # Causal engine output
    root_cause_key: Optional[str] = None      # "node1::1234"
    root_cause_name: str = ""
    root_cause_pid: int = 0
    root_cause_node_id: str = ""
    confidence: float = 0.0
    pc_agreed: bool = False
    granger_agreed: bool = False
    causal_out_degree: int = 0

    # Remediation
    action_taken: str = "none"           # restart / throttle / rollback / none
    action_target: str = ""
    action_time: Optional[float] = None
    action_success: Optional[bool] = None
    action_output: str = ""

    # Naive mode comparison
    naive_would_restart: list[str] = field(default_factory=list)  # all anomalous node_keys
    unnecessary_restarts_avoided: int = 0  # = len(naive_would_restart) - 1

    # Counterfactual validation
    validation_outcome: ValidationOutcome = ValidationOutcome.PENDING
    validation_window_sec: float = 60.0
    validation_completed_at: Optional[float] = None
    predicted_victims: list[str] = field(default_factory=list)
    recovered_victims: list[str] = field(default_factory=list)
    unrecovered_victims: list[str] = field(default_factory=list)

    # Duration
    resolved_at: Optional[float] = None

    def to_dict(self) -> dict:
        d = {
            "incident_id": self.incident_id,
            "detected_at": self.detected_at,
            "status": self.status.value,
            "anomalous_nodes": [
                {
                    "node_key": a.node_key,
                    "pid": a.pid,
                    "name": a.name,
                    "node_id": a.node_id,
                    "anomaly_score": a.anomaly_score,
                    "feature_importances": a.feature_importances,
                }
                for a in self.anomalous_nodes
            ],
            "root_cause_key": self.root_cause_key,
            "root_cause_name": self.root_cause_name,
            "root_cause_pid": self.root_cause_pid,
            "root_cause_node_id": self.root_cause_node_id,
            "confidence": self.confidence,
            "pc_agreed": self.pc_agreed,
            "granger_agreed": self.granger_agreed,
            "causal_out_degree": self.causal_out_degree,
            "action_taken": self.action_taken,
            "action_target": self.action_target,
            "action_time": self.action_time,
            "action_success": self.action_success,
            "action_output": self.action_output,
            "naive_would_restart": self.naive_would_restart,
            "unnecessary_restarts_avoided": self.unnecessary_restarts_avoided,
            "validation_outcome": self.validation_outcome.value,
            "validation_window_sec": self.validation_window_sec,
            "validation_completed_at": self.validation_completed_at,
            "predicted_victims": self.predicted_victims,
            "recovered_victims": self.recovered_victims,
            "unrecovered_victims": self.unrecovered_victims,
            "resolved_at": self.resolved_at,
            "duration_sec": (
                (self.resolved_at - self.detected_at)
                if self.resolved_at else None
            ),
        }
        return d


class IncidentStore:
    """
    Thread-safe in-memory store for incidents.
    Keeps the last MAX_INCIDENTS incidents.
    """

    MAX_INCIDENTS = 100

    def __init__(self):
        self._incidents: list[Incident] = []
        self._lock = threading.RLock()
        self._counter: int = 0  # sequential incident counter
        # Stats
        self.total_remediations = 0
        self.total_validations_success = 0
        self.total_validations_miss = 0
        self.total_unnecessary_restarts_avoided = 0

    def create(self, anomalous_nodes: list[AnomalyEntry]) -> Incident:
        """Create and store a new incident with a sequential integer ID."""
        with self._lock:
            self._counter += 1
            inc = Incident(
                incident_id=str(self._counter),
                anomalous_nodes=anomalous_nodes,
            )
            self._incidents.append(inc)
            if len(self._incidents) > self.MAX_INCIDENTS:
                self._incidents.pop(0)
        return inc

    def update(self, incident: Incident) -> None:
        """Mark that an incident was updated (no-op here, incident is already mutated)."""
        # Since we store references, mutations to the incident are reflected automatically.
        # But update the global stats if status changed.
        with self._lock:
            if incident.action_taken not in ("none", ""):
                self.total_remediations = sum(
                    1 for i in self._incidents if i.action_taken not in ("none", "")
                )
            self.total_unnecessary_restarts_avoided = sum(
                i.unnecessary_restarts_avoided for i in self._incidents
            )
            self.total_validations_success = sum(
                1 for i in self._incidents if i.validation_outcome == ValidationOutcome.SUCCESS
            )
            self.total_validations_miss = sum(
                1 for i in self._incidents if i.validation_outcome == ValidationOutcome.MISS
            )

    def get_active(self) -> list[Incident]:
        """Return incidents that are still open (not resolved/no_action)."""
        with self._lock:
            return [
                i for i in self._incidents
                if i.status not in (
                    IncidentStatus.RESOLVED,
                    IncidentStatus.NO_ACTION,
                    IncidentStatus.CAUSAL_MISS,
                )
            ]

    def all(self) -> list[Incident]:
        with self._lock:
            return list(self._incidents)

    def to_dict(self) -> dict:
        with self._lock:
            return {
                "incidents": [i.to_dict() for i in reversed(self._incidents)],  # newest first
                "stats": {
                    "total_incidents": len(self._incidents),
                    "total_remediations": self.total_remediations,
                    "total_validations_success": self.total_validations_success,
                    "total_validations_miss": self.total_validations_miss,
                    "total_unnecessary_restarts_avoided": self.total_unnecessary_restarts_avoided,
                },
            }
