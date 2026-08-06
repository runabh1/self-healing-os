"""
Remediation Dispatcher — sends POST /remediate to the root-cause node.

Confidence gating:
  - confidence >= HIGH_THRESHOLD (0.70): auto-remediate root cause only
  - confidence >= MED_THRESHOLD (0.40): log recommendation, NO action
  - confidence < 0.40: log uncertainty, NO action

Key design constraints:
  - NEVER sends remediation to victim (downstream) nodes
  - All dispatches are logged with timestamp, confidence, and method agreement
  - Supports dry_run mode (logs without sending HTTP request)
"""

from __future__ import annotations

import logging
import time
from typing import Optional

import httpx

from ..remediation.ranker import RootCauseCandidate
from ..store.incident_store import Incident, IncidentStatus

logger = logging.getLogger(__name__)

HIGH_THRESHOLD = 0.70
MED_THRESHOLD = 0.40


class RemediationDispatcher:
    """
    Dispatches remediation actions to node agents via POST /remediate.
    """

    def __init__(
        self,
        node_urls: dict[str, str],   # {node_id: "http://..."}
        dry_run: bool = False,
        http_timeout_sec: float = 10.0,
    ):
        self.node_urls = node_urls
        self.dry_run = dry_run
        self.http_timeout_sec = http_timeout_sec

    def _get_node_url(self, node_id: str) -> Optional[str]:
        url = self.node_urls.get(node_id)
        if not url:
            logger.error(f"No URL registered for node '{node_id}'")
        return url

    def _determine_action(self, candidate: RootCauseCandidate) -> str:
        """Choose remediation action based on dominant anomaly feature."""
        features = candidate.feature_importances
        if not features:
            return "restart"

        top_feature = max(features, key=features.get)
        # Map feature to action
        if "memory" in top_feature:
            return "restart"   # memory leaks are best fixed by restart
        elif "fd" in top_feature:
            return "restart"   # fd leaks also need restart
        elif "cpu" in top_feature:
            return "throttle"  # CPU hog → throttle first
        elif "futex" in top_feature:
            return "restart"   # deadlock → restart
        else:
            return "restart"

    def dispatch(
        self,
        incident: Incident,
        candidate: RootCauseCandidate,
    ) -> bool:
        """
        Gate on confidence and dispatch remediation.

        Returns True if action was taken (or would be in dry_run).
        Updates the incident record in-place.
        """
        confidence = candidate.consensus_confidence
        action = self._determine_action(candidate)

        incident.root_cause_key = candidate.node_key
        incident.root_cause_name = candidate.name
        incident.root_cause_pid = candidate.pid
        incident.root_cause_node_id = candidate.node_id
        incident.confidence = confidence
        incident.causal_out_degree = candidate.causal_out_degree
        incident.predicted_victims = candidate.predicted_victims

        # Naive mode comparison: only record the naive restart count if we
        # actually take an action (i.e., we're above the HIGH_THRESHOLD).
        # For recommendations or no-action, leave this at zero.

        if confidence >= HIGH_THRESHOLD:
            return self._execute_remediation(incident, candidate, action)

        elif confidence >= MED_THRESHOLD:
            logger.warning(
                f"[INCIDENT {incident.incident_id}] RECOMMEND ONLY — "
                f"confidence {confidence:.2f} < {HIGH_THRESHOLD}. "
                f"Root cause candidate: {candidate.name} ({candidate.node_key}). "
                f"Action would be: {action}. "
                f"Reason: PC and Granger do not both agree."
            )
            incident.status = IncidentStatus.NO_ACTION
            incident.action_taken = "recommendation_only"
            incident.action_target = candidate.node_key
            # No restarts avoided when we didn't take action
            incident.naive_would_restart = []
            incident.unnecessary_restarts_avoided = 0
            return False

        else:
            logger.warning(
                f"[INCIDENT {incident.incident_id}] UNCERTAIN — "
                f"confidence {confidence:.2f} < {MED_THRESHOLD}. "
                f"No action taken. Logging for review."
            )
            incident.status = IncidentStatus.NO_ACTION
            incident.action_taken = "none"
            # No restarts avoided when no action taken
            incident.naive_would_restart = []
            incident.unnecessary_restarts_avoided = 0
            return False

    def _execute_remediation(
        self,
        incident: Incident,
        candidate: RootCauseCandidate,
        action: str,
    ) -> bool:
        """Send POST /remediate to the root-cause node."""
        node_url = self._get_node_url(candidate.node_id)
        if not node_url:
            incident.status = IncidentStatus.NO_ACTION
            incident.action_taken = "failed_no_url"
            return False

        service_name = f"{candidate.name}.service"

        log_prefix = f"[INCIDENT {incident.incident_id}]"
        logger.warning(
            f"{log_prefix} DISPATCHING REMEDIATION — "
            f"action={action} service={service_name} "
            f"node={candidate.node_id} confidence={candidate.consensus_confidence:.2f} "
            f"{'[DRY RUN]' if self.dry_run else '[LIVE]'}"
        )

        incident.status = IncidentStatus.REMEDIATING
        incident.action_taken = action
        incident.action_target = service_name
        incident.action_time = time.time()

        # Record naive-mode comparison now that we're taking action
        incident.naive_would_restart = [a.node_key for a in incident.anomalous_nodes]
        incident.unnecessary_restarts_avoided = max(0, len(incident.naive_would_restart) - 1)

        if self.dry_run:
            incident.status = IncidentStatus.DRY_RUN
            incident.action_taken = action
            incident.action_success = True
            incident.action_output = f"[DRY RUN] Would execute: {action} on {service_name}"
            logger.info(f"{log_prefix} {incident.action_output}")
            return True

        try:
            resp = httpx.post(
                f"{node_url}/remediate",
                json={
                    "action": action,
                    "target_service": service_name,
                    "reason": (
                        f"Incident {incident.incident_id}: "
                        f"causal root cause identified with confidence {candidate.consensus_confidence:.2f}"
                    ),
                },
                timeout=self.http_timeout_sec,
            )
            data = resp.json()
            incident.action_success = data.get("success", False)
            incident.action_output = data.get("output", "")

            if incident.action_success:
                logger.info(f"{log_prefix} Remediation SUCCESS: {incident.action_output}")
            else:
                logger.error(f"{log_prefix} Remediation FAILED: {incident.action_output}")

            return incident.action_success

        except Exception as e:
            incident.action_success = False
            incident.action_output = str(e)
            logger.error(f"{log_prefix} Remediation request failed: {e}")
            return False
