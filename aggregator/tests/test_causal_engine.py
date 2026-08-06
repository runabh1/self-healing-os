"""
Unit tests for the Causal Engine consensus logic.

Tests the 4-case consensus table:
  PC ✓ + Granger ✓ → confidence ≥ 0.70 → auto_remediate
  PC ✓ + Granger ✗ → confidence 0.40–0.69 → recommend_only
  PC ✗ + Granger ✓ → confidence 0.40–0.69 → recommend_only
  PC ✗ + Granger ✗ → confidence < 0.40 → log_uncertainty

Also tests the anomaly matrix builder and the PC/Granger wrappers
with synthetic time series.
"""

from __future__ import annotations

import sys
import os
import time
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path

import numpy as np

# Make aggregator importable
sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from aggregator.causal.causal_engine import CausalEngine, HIGH_CONFIDENCE, MED_CONFIDENCE


class TestCausalEngineConsensus(unittest.TestCase):
    """Test the consensus logic with mocked PC and Granger results."""

    def setUp(self):
        self.engine = CausalEngine(min_samples=5)

    def _make_history(self, n_vars=3, n_steps=30) -> dict[str, list[float]]:
        """Generate synthetic score history for n_vars processes."""
        rng = np.random.default_rng(42)
        return {
            f"node1::{i*100}": list(rng.uniform(0, 1, n_steps))
            for i in range(n_vars)
        }

    @patch("aggregator.causal.causal_engine.run_pc_algorithm")
    @patch("aggregator.causal.causal_engine.run_granger")
    def test_both_agree_high_confidence(self, mock_granger, mock_pc):
        """When both PC and Granger agree on an edge, confidence ≥ 0.70."""
        mock_pc.return_value = {
            "edges": [{"src": "A", "dst": "B", "direction": "directed", "weight": 1.0}],
            "error": None, "available": True,
        }
        mock_granger.return_value = {
            "edges": [{"src": "A", "dst": "B", "min_pvalue": 0.01, "lag": 1, "weight": 0.99, "direction": "directed"}],
            "error": None, "available": True,
        }
        history = {"A": [float(i % 2) for i in range(30)], "B": [float((i+1)%2) for i in range(30)]}
        result = self.engine.analyze(history)

        consensus = result.get("consensus_edges", [])
        # Find the A→B edge
        ab_edge = next((e for e in consensus if e["src"] == "A" and e["dst"] == "B"), None)
        self.assertIsNotNone(ab_edge, "A→B edge should be in consensus")
        self.assertGreaterEqual(ab_edge["confidence"], HIGH_CONFIDENCE)
        self.assertEqual(ab_edge["action_level"], "auto_remediate")
        self.assertTrue(ab_edge["pc_agreed"])
        self.assertTrue(ab_edge["granger_agreed"])

    @patch("aggregator.causal.causal_engine.run_pc_algorithm")
    @patch("aggregator.causal.causal_engine.run_granger")
    def test_only_pc_agrees_medium_confidence(self, mock_granger, mock_pc):
        """When only PC agrees, confidence should be 0.40–0.69."""
        mock_pc.return_value = {
            "edges": [{"src": "A", "dst": "B", "direction": "directed", "weight": 1.0}],
            "error": None, "available": True,
        }
        mock_granger.return_value = {"edges": [], "error": None, "available": True}
        history = {"A": [float(i) for i in range(30)], "B": [float(i+1) for i in range(30)]}
        result = self.engine.analyze(history)

        consensus = result.get("consensus_edges", [])
        ab_edge = next((e for e in consensus if e["src"] == "A" and e["dst"] == "B"), None)
        self.assertIsNotNone(ab_edge)
        self.assertGreaterEqual(ab_edge["confidence"], MED_CONFIDENCE)
        self.assertLess(ab_edge["confidence"], HIGH_CONFIDENCE)
        self.assertEqual(ab_edge["action_level"], "recommend_only")
        self.assertTrue(ab_edge["pc_agreed"])
        self.assertFalse(ab_edge["granger_agreed"])

    @patch("aggregator.causal.causal_engine.run_pc_algorithm")
    @patch("aggregator.causal.causal_engine.run_granger")
    def test_only_granger_agrees_medium_confidence(self, mock_granger, mock_pc):
        """When only Granger agrees, confidence should be 0.40–0.69."""
        mock_pc.return_value = {"edges": [], "error": None, "available": True}
        mock_granger.return_value = {
            "edges": [{"src": "A", "dst": "B", "min_pvalue": 0.02, "lag": 2, "weight": 0.98, "direction": "directed"}],
            "error": None, "available": True,
        }
        history = {"A": [float(i) for i in range(30)], "B": [float(i+2) for i in range(30)]}
        result = self.engine.analyze(history)

        consensus = result.get("consensus_edges", [])
        ab_edge = next((e for e in consensus if e["src"] == "A" and e["dst"] == "B"), None)
        self.assertIsNotNone(ab_edge)
        self.assertGreaterEqual(ab_edge["confidence"], MED_CONFIDENCE)
        self.assertLess(ab_edge["confidence"], HIGH_CONFIDENCE)
        self.assertEqual(ab_edge["action_level"], "recommend_only")
        self.assertFalse(ab_edge["pc_agreed"])
        self.assertTrue(ab_edge["granger_agreed"])

    @patch("aggregator.causal.causal_engine.run_pc_algorithm")
    @patch("aggregator.causal.causal_engine.run_granger")
    def test_neither_agrees_no_edges(self, mock_granger, mock_pc):
        """When neither agrees, no consensus edges should appear."""
        mock_pc.return_value = {"edges": [], "error": None, "available": True}
        mock_granger.return_value = {"edges": [], "error": None, "available": True}
        history = {"A": [0.1] * 30, "B": [0.1] * 30}
        result = self.engine.analyze(history)

        self.assertEqual(len(result.get("consensus_edges", [])), 0)

    def test_insufficient_samples_returns_message(self):
        """Should gracefully handle too-short history."""
        short_history = {"A": [0.5, 0.6], "B": [0.4, 0.7]}
        result = self.engine.analyze(short_history)
        self.assertIn("message", result)
        self.assertEqual(len(result.get("consensus_edges", [])), 0)

    def test_single_variable_returns_empty(self):
        """Single variable = no causal pairs to test."""
        history = {"A": [float(i % 2) for i in range(30)]}
        result = self.engine.analyze(history)
        # Should not crash; may return empty or message
        self.assertIsInstance(result, dict)


class TestGlobalGraphBuilder(unittest.TestCase):
    """Test graph growth safety and pruning behavior."""

    def test_graph_prunes_to_max_nodes(self):
        """Repeated updates should not let the graph grow without bound."""
        from aggregator.graph_builder import GlobalGraphBuilder

        builder = GlobalGraphBuilder(max_nodes=2)
        for i in range(3):
            builder.update_node(
                "node1",
                {
                    "timestamp": time.time(),
                    "processes": [{"pid": 100 + i, "name": f"proc{i}", "anomaly_score": 0.1}],
                    "graph": {"edges": []},
                },
            )

        self.assertLessEqual(builder.graph.number_of_nodes(), 2)


class TestAnomalyMatrixBuilder(unittest.TestCase):
    """Test the anomaly matrix alignment logic."""

    def setUp(self):
        self.engine = CausalEngine(min_samples=5)

    def test_matrix_shape_aligned(self):
        """All history series should be aligned to the minimum length."""
        history = {
            "A": list(range(50)),
            "B": list(range(30)),
            "C": list(range(40)),
        }
        matrix, labels = self.engine._build_anomaly_matrix(history)
        self.assertEqual(matrix.shape[0], 30)  # min length
        self.assertEqual(matrix.shape[1], 3)   # 3 variables
        self.assertIn("A", labels)
        self.assertIn("B", labels)
        self.assertIn("C", labels)

    def test_below_min_samples_returns_empty(self):
        """History shorter than min_samples should return empty matrix."""
        history = {"A": [0.1, 0.2], "B": [0.3, 0.4]}
        matrix, labels = self.engine._build_anomaly_matrix(history)
        self.assertEqual(matrix.size, 0)


class TestRootCauseRanker(unittest.TestCase):
    """Test root-cause ranker scoring."""

    def test_higher_out_degree_ranks_first(self):
        """A process with more causal successors should rank higher."""
        import networkx as nx
        from aggregator.remediation.ranker import RootCauseRanker

        graph = nx.DiGraph()
        # A has anomaly_score=0.8, B has 0.7, C has 0.6
        for node, score in [("A", 0.8), ("B", 0.7), ("C", 0.6)]:
            graph.add_node(node, anomaly_score=score, is_anomalous=True,
                           pid=100, name=node, node_id="node1",
                           feature_importances={})
        # A causes B and C (out-degree=2), B causes nothing (out-degree=0)
        causal_edges = [
            {"src": "A", "dst": "B", "confidence": 0.9, "pc_agreed": True, "granger_agreed": True},
            {"src": "A", "dst": "C", "confidence": 0.85, "pc_agreed": True, "granger_agreed": True},
        ]

        ranker = RootCauseRanker(anomaly_threshold=0.5)
        candidates = ranker.rank(graph, causal_edges)

        self.assertGreater(len(candidates), 0)
        self.assertEqual(candidates[0].node_key, "A",
                         "A should rank first (highest out-degree)")

    def test_no_anomalous_nodes_returns_empty(self):
        """With no anomalous nodes, should return empty list."""
        import networkx as nx
        from aggregator.remediation.ranker import RootCauseRanker

        graph = nx.DiGraph()
        graph.add_node("A", anomaly_score=0.1, is_anomalous=False, pid=1, name="A", node_id="n1", feature_importances={})
        ranker = RootCauseRanker(anomaly_threshold=0.5)
        result = ranker.rank(graph, [])
        self.assertEqual(result, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
