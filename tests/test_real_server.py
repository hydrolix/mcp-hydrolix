"""The assembled server, driven the way clients drive it (HDX-13317).

Other tests exercise the middlewares on hand-built servers. These run the real
``mcp_server.mcp`` over a real transport, on the handshake protocol and on the
sessionless one, so a middleware that is no longer registered or a FastMCP
upgrade that changes dispatch shows up here. Synthetic values only; no cluster.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing as mp
import os
import sys
from concurrent.futures import ProcessPoolExecutor

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

SESSIONLESS = "2026-07-28"
# "auto" is how current clients connect; against this server it settles on SESSIONLESS.
MODES = ["legacy", "auto"]


def _probe_http(mode: str) -> dict:
    """Run the app under uvicorn in this process and report what clients and operators see."""
    import logging
    import socket

    import httpx
    import jwt
    import uvicorn
    from fastmcp.client.transports import StreamableHttpTransport
    from fastmcp.exceptions import ToolError
    from prometheus_client import REGISTRY

    from mcp_hydrolix import mcp_server
    from mcp_hydrolix.middlewares.request_attribution import current_attribution
    from mcp_hydrolix.webapp import create_app

    @mcp_server.mcp.tool
    async def probe() -> dict:
        got = current_attribution()
        return {"agent": got.agent, "model": got.model, "session": got.session}

    @mcp_server.mcp.tool
    async def boom() -> str:
        raise ToolError("boom")

    async def hang(*_args) -> None:
        await asyncio.sleep(30)

    logs: list[dict] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            keys = ("service_account_id", "tool_name", "reason")
            found = {k: getattr(record, k) for k in keys if hasattr(record, k)}
            logs.append({"message": record.getMessage()} | found)

    loggers = ("mcp_hydrolix.sa_attribution", "mcp_hydrolix.auth.mcp_providers")
    for name in (*loggers, mcp_server.logger.name):
        logger = logging.getLogger(name)
        logger.addHandler(Capture())
        logger.setLevel(logging.INFO)

    def token(**changes) -> str:
        claims = {"sub": "synthetic", "iss": "test", "iat": 1, "exp": 9999999999} | changes
        return jwt.encode({k: v for k, v in claims.items() if v is not None}, "k" * 32)

    def drain() -> list[dict]:
        taken = logs[:]
        logs.clear()
        return taken

    async def run() -> dict:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            port = sock.getsockname()[1]
            config = uvicorn.Config(create_app(), log_level="critical", lifespan="on")
            server = uvicorn.Server(config)
            serving = asyncio.create_task(server.serve(sockets=[sock]))
            async with asyncio.timeout(15):
                while not server.started:
                    await asyncio.sleep(0.02)
            base = f"http://127.0.0.1:{port}"
            url = f"{base}/mcp"
            out: dict = {"version": mcp_server.SERVER_VERSION}

            def connect(bearer: str) -> Client:
                return Client(StreamableHttpTransport(url, auth=bearer), mode=mode)

            async with connect(token()) as client:
                out["server_version"] = client.server_info.version
                drain()
                meta = {"io.hydrolix/agent": "synth/1", "io.hydrolix/model": "m"}
                out["probe"] = (await client.call_tool("probe", meta=meta)).data
                out["probe_logs"] = drain()
                for name in ("boom", "no_such_tool"):
                    await client.call_tool(name, raise_on_error=False)

            async def post(method: str, params: dict, bearer: str, raw) -> httpx.Response:
                headers = {
                    "accept": "application/json, text/event-stream",
                    "authorization": f"Bearer {bearer}",
                }
                if mode == "auto":
                    headers |= {"mcp-protocol-version": SESSIONLESS, "mcp-method": method}
                    prefix = "io.modelcontextprotocol/"
                    params = params | {
                        "_meta": {
                            f"{prefix}protocolVersion": SESSIONLESS,
                            f"{prefix}clientInfo": {"name": "synth", "version": "1"},
                            f"{prefix}clientCapabilities": {},
                        }
                    }
                body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
                return await raw.post(url, json=body, headers=headers)

            async with httpx.AsyncClient(trust_env=False) as raw:

                async def reply(method: str, params: dict) -> dict:
                    text = (await post(method, params, token(), raw)).text
                    data = [x[6:] for x in text.splitlines() if x.startswith("data: ")]
                    return json.loads(data[0] if data else text)

                drain()
                out["unknown_method"] = (await reply("no/such", {}))["error"]["code"]
                out["unknown_method_logs"] = drain()
                out["listen"] = (await reply("subscriptions/listen", {"notifications": {}}))[
                    "error"
                ]
                out["malformed"] = "error" in await reply("tools/call", {"arguments": {}})

            own_credential_used = []

            async def own_credential(_pool, credential):
                own_credential_used.append(credential)
                raise RuntimeError("no cluster")

            real_client = mcp_server.create_hydrolix_client
            mcp_server.create_hydrolix_client = own_credential
            out["bad_tokens"] = {}
            bad = {
                "expired": token(exp=2),
                "early": token(iat=9999999999),
                "no_sub": token(sub=None),
                "garbage": "not-a-jwt",
            }
            async with httpx.AsyncClient(trust_env=False) as raw:
                for label, bearer in bad.items():
                    drain()
                    got = {}
                    for method in ("initialize", "tools/list", "tools/call"):
                        reply = await post(method, {}, bearer, raw)
                        got[method] = [reply.status_code, reply.headers.get("www-authenticate")]
                    got["warnings"] = drain()
                    auth = {"authorization": f"Bearer {bearer}"}
                    got["health"] = (await raw.get(f"{base}/health", headers=auth)).status_code
                    drain()
                    got["leaked"] = bearer in json.dumps(got)
                    out["bad_tokens"][label] = got
                out["own_credential_used"] = len(own_credential_used)
                out["health_without_token"] = (await raw.get(f"{base}/health")).status_code
            mcp_server.create_hydrolix_client = real_client
            try:
                async with connect(bad["expired"]) as client:
                    await client.list_tools()
                out["expired_client"] = "connected"
            except Exception as exc:
                out["expired_client"] = str(exc)
            drain()

            mcp_server.create_hydrolix_client = hang
            try:
                async with connect(token()) as client:
                    await client.call_tool("list_databases", timeout=6)
            except Exception as exc:
                out["timeout_error"] = type(exc).__name__
            out["timeout_logs"] = [x["message"] for x in drain()]

            server.should_exit = True
            await asyncio.wait_for(serving, 15)
        return out

    out = asyncio.run(run())
    out["metrics"] = {
        f"{s.name}:{':'.join(s.labels.values())}": s.value
        for metric in REGISTRY.collect()
        if metric.name.startswith("mcp_hydrolix_")
        for s in metric.samples
        if s.name.endswith(("_total", "_count", "active_requests"))
    }
    return out


@pytest.fixture(scope="module", params=MODES)
def http(request) -> dict:
    """One run of the probe per protocol, in a fresh interpreter with metrics enabled."""
    env = {
        "HYDROLIX_URL": "https://example.invalid",
        "HYDROLIX_METRICS_ENABLED": "true",
        "HYDROLIX_MCP_SERVER_TRANSPORT": "http",
        "HYDROLIX_MCP_REQUEST_TIMEOUT": "2",
    }
    with pytest.MonkeyPatch.context() as patch:
        for key, value in env.items():
            patch.setenv(key, value)
        patch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
        with ProcessPoolExecutor(max_workers=1, mp_context=mp.get_context("spawn")) as pool:
            return pool.submit(_probe_http, request.param).result(timeout=90)


def test_server_reports_its_own_version(http):
    assert http["server_version"] == http["version"]


def test_attribution_reaches_tools_without_a_session(http):
    assert http["probe"] == {"agent": "synth/1", "model": "m", "session": None}


def test_requests_are_logged_with_the_service_account(http):
    expected = {
        "message": "mcp_request",
        "service_account_id": "synthetic",
        "tool_name": "probe",
    }
    assert expected in http["probe_logs"]
    assert {"message": "mcp_request", "service_account_id": "synthetic"} in http[
        "unknown_method_logs"
    ]


def test_clients_cannot_hold_subscription_streams_open(http):
    assert http["listen"]["code"] == -32601


def test_malformed_requests_get_protocol_errors(http):
    assert http["unknown_method"] == -32601
    assert http["malformed"]


@pytest.mark.parametrize(
    ("label", "reason"),
    [
        ("expired", "has expired"),
        ("early", "not valid yet"),
        ("no_sub", "no 'sub' claim"),
        ("garbage", "is invalid"),
    ],
)
def test_bad_token_is_turned_away_with_the_reason_logged(http, label, reason):
    got = http["bad_tokens"][label]
    for method in ("initialize", "tools/list", "tools/call"):
        status, challenge = got[method]
        assert status == 401
        assert 'error="invalid_token"' in challenge
    assert [w["message"] for w in got["warnings"]] == ["mcp_request_unusable_token"] * 3
    assert all(reason in w["reason"] for w in got["warnings"])
    assert not got["leaked"]


def test_health_does_not_answer_a_bad_token_with_its_own_credential(http):
    assert {got["health"] for got in http["bad_tokens"].values()} == {401}
    assert http["own_credential_used"] == 0
    assert http["health_without_token"] == 503, "without a token it still tries the cluster"


def test_client_with_an_expired_token_cannot_connect(http):
    assert http["expired_client"] != "connected"


def test_timed_out_call_is_counted_and_logged_as_cancelled(http):
    assert http["timeout_error"]
    assert any(m.startswith("Stopped waiting for a command") for m in http["timeout_logs"])
    assert http["metrics"]["mcp_hydrolix_queries_total:cancelled"] == 1


def test_tool_metrics(http):
    got = http["metrics"]
    calls = {k: v for k, v in got.items() if k.startswith("mcp_hydrolix_tool_calls_total")}
    assert calls == {
        "mcp_hydrolix_tool_calls_total:probe:success": 1,
        "mcp_hydrolix_tool_calls_total:boom:error": 1,
        "mcp_hydrolix_tool_calls_total:no_such_tool:error": 1,
        "mcp_hydrolix_tool_calls_total:list_databases:cancelled": 1,
    }
    assert got["mcp_hydrolix_tool_call_duration_seconds_count:boom"] == 1
    assert got["mcp_hydrolix_active_requests:"] == 0


_STDIO_SERVER = """
from mcp_hydrolix.mcp_server import mcp
from mcp_hydrolix.middlewares.request_attribution import current_attribution

@mcp.tool
def probe() -> str:
    return current_attribution().session or ""

mcp.run(transport="stdio", show_banner=False)
"""


@pytest.mark.parametrize("mode", MODES)
async def test_stdio_session_groups_one_run(mode):
    env = dict(os.environ) | {
        "HYDROLIX_URL": "https://example.invalid",
        "HYDROLIX_MCP_SERVER_TRANSPORT": "stdio",
    }

    async def sessions() -> set[str]:
        transport = StdioTransport(sys.executable, ["-c", _STDIO_SERVER], env=env, keep_alive=False)
        async with Client(transport, mode=mode) as client:
            return {(await client.call_tool("probe")).data for _ in range(3)}

    first, second = await asyncio.gather(sessions(), sessions())
    assert len(first) == len(second) == 1
    assert "" not in first
    assert first != second
