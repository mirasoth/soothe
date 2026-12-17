"""Graph-node flush of deferred CE status mutations."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from soothe.sloop.orchestrator.builder import build_strange_loop_graph


@pytest.mark.asyncio
async def test_graph_node_flushes_deferred_ce_status() -> None:
    """A station's deferred CE writes converge at the graph-node boundary."""
    ctx = MagicMock()
    ctx.ce = MagicMock()
    ctx.ce.save_if_dirty = AsyncMock()
    compiled = build_strange_loop_graph(ctx)
    node_fn = compiled.nodes["enter_loop"].bound.afunc

    await node_fn({})

    ctx.ce.save_if_dirty.assert_awaited_once()
