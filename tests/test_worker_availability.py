"""Work that a client abandons must not take the worker down with it (HDX-13317).

FastMCP 4 cancels a tool when its request ends early. Blocking calls keep running in
their threads after that, and the event loop's default thread pool, which every new
Hydrolix client needs, is small. These tests shrink it to make exhaustion immediate.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import clickhouse_connect.driver
import pytest

from mcp_hydrolix import mcp_server

POOL_THREADS = 2


@pytest.fixture
async def small_default_pool():
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(POOL_THREADS))


async def test_abandoned_queries_do_not_block_new_ones(monkeypatch, small_default_pool):
    release = threading.Event()
    running = threading.Semaphore(0)

    class SyncClient:
        """Stands in for the driver's blocking client; the async wrapper is the real one."""

        server_version = "test"

        def query(self, query=None, **_kwargs):
            if "slow" in query:
                running.release()
                release.wait(30)
            return SimpleNamespace(result_rows=[[1]], column_names=["x"])

        def close(self):
            pass

    monkeypatch.setattr(clickhouse_connect.driver, "create_client", lambda **_: SyncClient())
    try:
        abandoned = []
        for _ in range(POOL_THREADS + 1):
            abandoned.append(asyncio.create_task(mcp_server.execute_query("SELECT 'slow'")))
        async with asyncio.timeout(10):
            while running._value < len(abandoned):
                await asyncio.sleep(0.01)
        # The deadline covers the clean-up too: it must not wait for the running queries.
        async with asyncio.timeout(5):
            for task in abandoned:
                task.cancel()
            await asyncio.gather(*abandoned, return_exceptions=True)
            result = await mcp_server.execute_query("SELECT 1")
        assert result["rows"] == [[1]]
    finally:
        release.set()
