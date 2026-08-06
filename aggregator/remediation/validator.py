"""
Counterfactual Validator — verifies that remediation caused predicted recovery.

After a remediation action:
  1. Computes the predicted recovery window based on causal lag estimates
  2. Monitors downstream (victim) nodes during that window
  3. Evaluates whether their anomaly scores returned to baseline (< threshold)

Outcomes:
  - SUCCESS: all predicted victims recovered within the window
  - MISS:    victims did NOT recover → update causal model (decay edge weights)
  - TIMEOUT: window expired, recovery status unclear

Online feedback loop:
  - SUCCESS → reinforce causal edge weights (+0.05, capped at 1.0)
  - MISS    → decay causal edge weights (*0.9 per miss)
  This gives the causal graph a memory of which edges led to wrong diagnoses.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Optional

from ..graph_builder import GlobalGraphBuilder
from ..store.incident_store import Incident, IncidentStatus, ValidationOutcome

logger = logging.getLogger(__name__)

ANOMALY_RECOVERY_THRESHOLD = 0.40   # below this = recovered
EDGE_DECAY_FACTOR = 0.90
EDGE_REINFORCE_DELTA = 0.05


class CounterfactualValidator:
    """
    Monitors post-remediation recovery and updates the causal graph.
    Runs as an async task in the background after each remediation.
    """

    def __init__(
        self,
        graph_builder: GlobalGraphBuilder,
        check_interval_sec: float = 5.0,
    ):
        self.graph_builder = graph_builder
        self.check_interval_sec = check_interval_sec

    async def validate(
        self,
        incident: Incident,
        get_current_scores: Callable[[str], float],
    ) -> ValidationOutcome:
        """
        Monitor recovery of predicted victims and update the causal model.

        Args:
            incident:            The incident being validated (mutated in-place).
            get_current_scores:  Callable(node_key) → current anomaly score.
                                 Called repeatedly during the window.

        Returns:
            The validation outcome.
        """
        if not incident.predicted_victims:
            logger.info(
                f"[VALIDATE {incident.incident_id}] No predicted victims — "
                "skipping validation (self-contained fault)."
            )
            incident.validation_outcome = ValidationOutcome.SUCCESS
            incident.validation_completed_at = time.time()
            incident.status = IncidentStatus.RESOLVED
            return ValidationOutcome.SUCCESS

        incident.status = IncidentStatus.VALIDATING
        window_sec = incident.validation_window_sec
        end_time = time.time() + window_sec

        victims_to_watch = set(incident.predicted_victims)
        recovered = set()
        not_recovered = set(victims_to_watch)

        logger.info(
            f"[VALIDATE {incident.incident_id}] Watching {len(victims_to_watch)} victims "
            f"for {window_sec:.0f}s recovery window ..."
        )

        while time.time() < end_time and not_recovered:
            await asyncio.sleep(self.check_interval_sec)

            newly_recovered = set()
            for vkey in not_recovered:
                score = get_current_scores(vkey)
                if score < ANOMALY_RECOVERY_THRESHOLD:
                    newly_recovered.add(vkey)
                    logger.info(
                        f"[VALIDATE {incident.incident_id}] "
                        f"Victim {vkey} recovered (score={score:.3f})"
                    )

            recovered.update(newly_recovered)
            not_recovered -= newly_recovered

        # --- Determine outcome ---
        incident.recovered_victims = list(recovered)
        incident.unrecovered_victims = list(not_recovered)
        incident.validation_completed_at = time.time()

        if not not_recovered:
            outcome = ValidationOutcome.SUCCESS
            logger.info(
                f"[VALIDATE {incident.incident_id}] VALIDATION SUCCESS — "
                f"all {len(recovered)} victims recovered."
            )
            # Reinforce edges from root cause to each recovered victim
            if incident.root_cause_key:
                for vkey in recovered:
                    self.graph_builder.reinforce_edge_weight(
                        incident.root_cause_key, vkey, EDGE_REINFORCE_DELTA
                    )
            incident.status = IncidentStatus.RESOLVED

        elif time.time() >= end_time and not_recovered:
            # Check if any recovered at all
            if recovered:
                # Partial recovery — still a miss on the unrecovered ones
                outcome = ValidationOutcome.MISS
            else:
                outcome = ValidationOutcome.MISS

            logger.warning(
                f"[VALIDATE {incident.incident_id}] CAUSAL MISS — "
                f"{len(not_recovered)} victims did NOT recover "
                f"within {window_sec:.0f}s window: {not_recovered}"
            )
            # Decay edges from root cause to unrecovered victims
            if incident.root_cause_key:
                for vkey in not_recovered:
                    self.graph_builder.decay_edge_weight(
                        incident.root_cause_key, vkey, EDGE_DECAY_FACTOR
                    )
            incident.status = IncidentStatus.CAUSAL_MISS

        else:
            outcome = ValidationOutcome.TIMEOUT
            incident.status = IncidentStatus.CAUSAL_MISS

        incident.validation_outcome = outcome
        incident.resolved_at = time.time()
        return outcome
