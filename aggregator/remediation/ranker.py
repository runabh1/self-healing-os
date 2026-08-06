"""
Root-Cause Ranker — ranks anomalous processes by causal out-degree and confidence.

Ranking factors (weighted sum):
  1. Causal out-degree: how many downstream anomalous nodes this node causes
     (higher = more likely root cause of the cascade)
  2. Anomaly onset: how early this process became anomalous relative to others
     (earlier onset = more likely root cause)
  3. Consensus confidence: the PC+Granger confidence for this node's causal edges
     (higher agreement = stronger evidence)
  4. Structural graph weight: existing dependency graph edges (decayed over time
     by the counterfactual validator)

Output: ranked list of RootCauseCandidate objects with composite scores.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Optional

import networkx as nx

logger = logging.getLogger(__name__)

# Weights for the composite score
W_OUT_DEGREE = 0.40
W_ONSET_RANK = 0.25
W_CONFIDENCE = 0.25
W_GRAPH_WEIGHT = 0.10


@dataclass
class RootCauseCandidate:
    """A single root-cause candidate with scoring breakdown."""
    node_key: str              # "node1::1234"
    pid: int
    name: str
    node_id: str
    anomaly_score: float
    causal_out_degree: int
    onset_rank: float          # 0=earliest, 1=latest (normalized)
    consensus_confidence: float
    graph_weight_sum: float
    composite_score: float
    predicted_victims: list[str] = field(default_factory=list)
    feature_importances: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "node_key": self.node_key,
            "pid": self.pid,
            "name": self.name,
            "node_id": self.node_id,
            "anomaly_score": self.anomaly_score,
            "causal_out_degree": self.causal_out_degree,
            "onset_rank": self.onset_rank,
            "consensus_confidence": self.consensus_confidence,
            "graph_weight_sum": self.graph_weight_sum,
            "composite_score": self.composite_score,
            "predicted_victims": self.predicted_victims,
            "feature_importances": self.feature_importances,
        }


class RootCauseRanker:
    """
    Ranks anomalous nodes in the incident subgraph by root-cause likelihood.
    """

    def __init__(
        self,
        anomaly_threshold: float = 0.5,
        min_anomalous_nodes: int = 1,
    ):
        self.anomaly_threshold = anomaly_threshold
        self.min_anomalous_nodes = min_anomalous_nodes

    def rank(
        self,
        global_graph: nx.DiGraph,
        causal_edges: list[dict],
        anomaly_onset_times: Optional[dict[str, float]] = None,
    ) -> list[RootCauseCandidate]:
        """
        Rank anomalous nodes by root-cause likelihood.

        Args:
            global_graph:        The full global dependency graph.
            causal_edges:        Consensus edges from CausalEngine.analyze().
            anomaly_onset_times: {node_key: timestamp_first_became_anomalous}

        Returns:
            Sorted list of RootCauseCandidate (highest composite_score first).
        """
        # Identify anomalous nodes
        anomalous_nodes = {
            n: d for n, d in global_graph.nodes(data=True)
            if d.get("anomaly_score", 0.0) >= self.anomaly_threshold
        }

        if len(anomalous_nodes) < self.min_anomalous_nodes:
            return []

        # Build a causal graph from consensus edges (only edges among anomalous nodes)
        anomalous_set = set(anomalous_nodes.keys())
        causal_graph = nx.DiGraph()
        causal_graph.add_nodes_from(anomalous_set)

        for edge in causal_edges:
            src = edge["src"]
            dst = edge["dst"]
            conf = edge.get("confidence", 0.0)
            if src in anomalous_set and dst in anomalous_set:
                causal_graph.add_edge(src, dst, confidence=conf)

        # --- Factor 1: Causal out-degree ---
        # Nodes with more outgoing causal edges are more likely root causes
        out_degrees = dict(causal_graph.out_degree())
        max_out_degree = max(out_degrees.values()) if out_degrees else 1

        # --- Factor 2: Anomaly onset rank ---
        # Earlier onset → lower rank value (0 = first to become anomalous)
        if anomaly_onset_times:
            sorted_by_onset = sorted(
                anomalous_set,
                key=lambda n: anomaly_onset_times.get(n, float("inf"))
            )
            onset_rank_map = {
                n: i / max(len(sorted_by_onset) - 1, 1)
                for i, n in enumerate(sorted_by_onset)
            }
        else:
            onset_rank_map = {n: 0.5 for n in anomalous_set}

        # --- Factor 3: Consensus confidence ---
        # Average confidence of all outgoing edges from this node
        node_confidence: dict[str, float] = {n: 0.0 for n in anomalous_set}
        for edge in causal_edges:
            src = edge["src"]
            if src in anomalous_set:
                node_confidence[src] = max(
                    node_confidence[src],
                    edge.get("confidence", 0.0)
                )

        # --- Factor 4: Graph structural weight ---
        # Sum of causal_weight on all outgoing edges in the global graph
        node_graph_weight: dict[str, float] = {n: 0.0 for n in anomalous_set}
        for n in anomalous_set:
            for _, _, edge_data in global_graph.out_edges(n, data=True):
                node_graph_weight[n] += edge_data.get("causal_weight", 0.0)

        max_graph_weight = max(node_graph_weight.values()) if node_graph_weight else 1.0

        # --- Build candidates ---
        candidates = []
        for node_key, node_data in anomalous_nodes.items():
            out_deg = out_degrees.get(node_key, 0)
            onset = onset_rank_map.get(node_key, 0.5)
            conf = node_confidence.get(node_key, 0.0)
            gw = node_graph_weight.get(node_key, 0.0)

            # Normalize factors to [0, 1]
            norm_out_degree = out_deg / max(max_out_degree, 1)
            norm_onset = 1.0 - onset  # invert: earlier onset = higher score
            norm_conf = conf  # already in [0, 1]
            norm_graph_weight = gw / max(max_graph_weight, 1.0)

            composite = (
                W_OUT_DEGREE * norm_out_degree
                + W_ONSET_RANK * norm_onset
                + W_CONFIDENCE * norm_conf
                + W_GRAPH_WEIGHT * norm_graph_weight
            )

            # Find predicted victims (direct causal successors in causal_graph)
            predicted_victims = list(causal_graph.successors(node_key))

            candidates.append(RootCauseCandidate(
                node_key=node_key,
                pid=node_data.get("pid", 0),
                name=node_data.get("name", ""),
                node_id=node_data.get("node_id", ""),
                anomaly_score=node_data.get("anomaly_score", 0.0),
                causal_out_degree=out_deg,
                onset_rank=onset,
                consensus_confidence=conf,
                graph_weight_sum=gw,
                composite_score=round(composite, 4),
                predicted_victims=predicted_victims,
                feature_importances=node_data.get("feature_importances", {}),
            ))

        candidates.sort(key=lambda c: c.composite_score, reverse=True)
        logger.info(
            f"Root-cause ranking: {len(candidates)} candidates, "
            f"top = {candidates[0].node_key if candidates else 'none'} "
            f"(score={candidates[0].composite_score:.3f})" if candidates else ""
        )
        return candidates
