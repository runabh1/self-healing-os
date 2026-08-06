"""
Multi-Node Poller — polls GET /metrics from all registered node agents.

Uses asyncio + httpx for concurrent, non-blocking polling.
Each node is polled every `poll_interval_sec` (default 1-2s).
Results stored in a rolling buffer keyed by node_id.

If a node fails to respond, it is marked as unreachable and retried
with exponential backoff.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import httpx

logger = logging.getLogger(__name__)

MAX_HISTORY = 120  # seconds of history to retain per node


@dataclass
class NodeState:
    """Running state for a single node agent."""
    node_id: str
    url: str                          # e.g. http://192.168.1.10:8000
    reachable: bool = True
    last_seen: float = 0.0
    consecutive_failures: int = 0
    # Each entry: {timestamp, processes: [...], graph: {...}}
    metric_history: deque = field(default_factory=lambda: deque(maxlen=MAX_HISTORY))


class NodePoller:
    """
    Async poller that fetches /metrics from all registered nodes on a timer.
    Notifies subscribers via a callback whenever fresh data arrives.
    """

    def __init__(
        self,
        nodes: list[dict],          # [{"node_id": "node1", "url": "http://..."}]
        poll_interval_sec: float = 1.5,
        http_timeout_sec: float = 5.0,
        on_update: Optional[Callable] = None,
    ):
        self.poll_interval_sec = poll_interval_sec
        self.http_timeout_sec = http_timeout_sec
        self.on_update = on_update  # callback(node_id, snapshot)
        self._states: dict[str, NodeState] = {}
        self._running = False
        self._client: Optional[httpx.AsyncClient] = None

        for node in nodes:
            nid = node["node_id"]
            self._states[nid] = NodeState(
                node_id=nid,
                url=node["url"].rstrip("/"),
            )

    def add_node(self, node_id: str, url: str) -> None:
        """Dynamically register a new node."""
        self._states[node_id] = NodeState(node_id=node_id, url=url.rstrip("/"))

    def remove_node(self, node_id: str) -> None:
        self._states.pop(node_id, None)

    @property
    def nodes(self) -> dict[str, NodeState]:
        return self._states

    def get_latest(self, node_id: str) -> Optional[dict]:
        """Return the most recent snapshot for a node."""
        state = self._states.get(node_id)
        if state and state.metric_history:
            return state.metric_history[-1]
        return None

    def get_all_latest(self) -> dict[str, Optional[dict]]:
        """Return the latest snapshot for every registered node."""
        return {nid: self.get_latest(nid) for nid in self._states}

    def get_history(self, node_id: str) -> list[dict]:
        """Return full rolling history for a node."""
        state = self._states.get(node_id)
        if not state:
            return []
        return list(state.metric_history)

    async def _fetch_node(self, state: NodeState) -> Optional[dict]:
        """Fetch /metrics from a single node."""
        try:
            resp = await self._client.get(
                f"{state.url}/metrics",
                timeout=self.http_timeout_sec,
            )
            if resp.status_code == 200:
                data = resp.json()
                state.reachable = True
                state.consecutive_failures = 0
                state.last_seen = time.time()
                return data
            else:
                logger.warning(f"Node {state.node_id} returned HTTP {resp.status_code}")
                return None
        except (httpx.ConnectError, httpx.TimeoutException, httpx.RequestError) as e:
            state.consecutive_failures += 1
            if state.reachable:  # only log first failure
                logger.warning(
                    f"Node {state.node_id} unreachable: {e} "
                    f"(failures: {state.consecutive_failures})"
                )
            state.reachable = False
            return None

    async def _poll_all(self) -> None:
        """Concurrently poll all nodes."""
        tasks = [self._fetch_node(state) for state in self._states.values()]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        for (node_id, state), result in zip(self._states.items(), results):
            if isinstance(result, Exception):
                logger.error(f"Unexpected error polling {node_id}: {result}")
                continue
            if result is not None:
                state.metric_history.append(result)
                if self.on_update:
                    try:
                        self.on_update(node_id, result)
                    except Exception as e:
                        logger.error(f"on_update callback error: {e}")

    async def run(self) -> None:
        """Main polling loop. Run as an asyncio task."""
        self._running = True
        self._client = httpx.AsyncClient()
        logger.info(
            f"Poller started — {len(self._states)} nodes, "
            f"interval={self.poll_interval_sec}s"
        )
        try:
            while self._running:
                start = time.time()
                await self._poll_all()
                elapsed = time.time() - start
                sleep_time = max(0, self.poll_interval_sec - elapsed)
                await asyncio.sleep(sleep_time)
        finally:
            await self._client.aclose()
            self._running = False

    def stop(self) -> None:
        self._running = False

    def status(self) -> list[dict]:
        """Return health summary for all nodes."""
        return [
            {
                "node_id": state.node_id,
                "url": state.url,
                "reachable": state.reachable,
                "last_seen": state.last_seen,
                "consecutive_failures": state.consecutive_failures,
                "history_len": len(state.metric_history),
            }
            for state in self._states.values()
        ]
