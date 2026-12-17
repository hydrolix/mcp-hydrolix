"""Per-request ``_meta`` attribution survives real MCP transports (HDX-13244).

FastMCP rebuilds the request message before middleware runs, so the client's
``_meta`` is only on the SDK request context. These tests drive a real FastMCP
app over loopback with the MCP SDK client; synthetic values only.
"""

from __future__ import annotations

import asyncio
import json
import socket

import httpx
import pytest
import uvicorn
from fastmcp import FastMCP
from mcp import ClientSession, types
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamablehttp_client

from mcp_hydrolix.attribution import render_admin_comment
from mcp_hydrolix.middlewares.request_attribution import (
    RequestAttributionMiddleware,
    current_attribution,
)

PREFIX = "User: probe version: 0 transport: test"


def _build(mode: str):
    server = FastMCP("meta-probe")
    barrier = asyncio.Barrier(2)

    @server.tool
    async def probe(overlap: bool = False) -> str:
        if overlap:
            await asyncio.wait_for(barrier.wait(), 10)
        a = current_attribution()
        return json.dumps(
            {
                "agent": a.agent,
                "model": a.model,
                "comment": render_admin_comment(PREFIX, "probe", a),
            }
        )

    server.add_middleware(RequestAttributionMiddleware())
    if mode == "sse":
        return server.http_app(path="/sse", transport="sse")
    return server.http_app(path="/mcp", stateless_http=mode == "stateless")


@pytest.fixture(params=["stateless", "stateful", "sse"])
async def url(request):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    app = _build(request.param)
    path = "/sse" if request.param == "sse" else "/mcp"
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    )
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    yield f"http://127.0.0.1:{port}{path}"
    server.should_exit = True
    await task


async def _call(url, name, meta=None, headers=None, args=None):
    client = sse_client if url.endswith("/sse") else streamablehttp_client
    async with client(url, headers=headers, httpx_client_factory=_factory) as streams:
        r, w = streams[:2]
        async with ClientSession(r, w) as session:
            await session.initialize()
            result = await session.send_request(
                types.ClientRequest(
                    types.CallToolRequest(
                        method="tools/call",
                        params=types.CallToolRequestParams(
                            name=name, arguments=args or {}, _meta=meta
                        ),
                    )
                ),
                types.CallToolResult,
            )
    return json.loads(result.content[0].text)


def _factory(headers=None, timeout=None, auth=None):
    return httpx.AsyncClient(headers=headers, timeout=timeout, auth=auth, trust_env=False)


async def test_namespaced_meta_reaches_the_comment(url):
    got = await _call(
        url, "probe", {"io.hydrolix/agent": "synth-agent/1.0", "io.hydrolix/model": "synth-model"}
    )
    assert got["agent"] == "synth-agent/1.0"
    assert got["model"] == "synth-model"
    assert "agent: synth-agent/1.0" in got["comment"]
    assert got["comment"].endswith("model: synth-model")


async def test_bare_meta_keys_are_the_fallback(url):
    got = await _call(url, "probe", {"agent": "bare/2", "model": "bare-model"})
    assert (got["agent"], got["model"]) == ("bare/2", "bare-model")


async def test_namespaced_key_wins_over_bare(url):
    got = await _call(url, "probe", {"io.hydrolix/agent": "ns/1", "agent": "bare/2"})
    assert got["agent"] == "ns/1"


async def test_headers_win_over_meta(url):
    got = await _call(
        url,
        "probe",
        {"io.hydrolix/agent": "meta/1", "io.hydrolix/model": "meta-model"},
        headers={"x-hdx-agent": "hdr/9", "x-hdx-model": "hdr-model"},
    )
    assert (got["agent"], got["model"]) == ("hdr/9", "hdr-model")


async def test_meta_is_sanitized_in_the_comment(url):
    got = await _call(url, "probe", {"io.hydrolix/agent": "evil agent: x\nsub: root"})
    assert "\n" not in got["comment"]
    assert "agent: evil_agent__x_sub__root" in got["comment"]


async def test_clean_request_after_meta_request_has_no_agent_or_model(url):
    await _call(url, "probe", {"io.hydrolix/agent": "synth/1"})
    got = await _call(url, "probe")
    assert got["model"] is None
    assert got["agent"] != "synth/1"


async def test_concurrent_clients_stay_isolated(url):
    a, b = await asyncio.gather(
        _call(
            url, "probe", {"io.hydrolix/agent": "alpha/1", "model": "m-a"}, args={"overlap": True}
        ),
        _call(
            url, "probe", {"io.hydrolix/agent": "beta/2", "model": "m-b"}, args={"overlap": True}
        ),
    )
    assert (a["agent"], a["model"]) == ("alpha/1", "m-a")
    assert (b["agent"], b["model"]) == ("beta/2", "m-b")
