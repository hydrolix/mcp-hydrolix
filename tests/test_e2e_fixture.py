"""Offline lifecycle and reference checks; no cluster required."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.e2e._fixture import (
    FixtureError,
    assert_result,
    load_fixture,
    provision,
    query_payload,
    request,
    verify_references,
)
from tests.e2e.test_fixture_queries import test_synthetic_fixture_queries as run_live_test

ORG, PROJECT, TABLE = [f"00000000-0000-0000-0000-{n:012d}" for n in range(1, 4)]
NAME = "mcp_fixture_" + "a" * 32


@pytest.fixture
def fixture():
    return load_fixture()


@pytest.mark.parametrize(
    "failure", [None, "create", "ingest", "body", "ownership", "delete", "pending", "both"]
)
def test_lifecycle(fixture, capsys, monkeypatch, failure):
    calls, created = [], {}
    sleeps = []
    monkeypatch.setattr("tests.e2e._fixture.time.sleep", sleeps.append)
    if failure == "pending":
        ticks = iter([0, 31])
        monkeypatch.setattr(
            "tests.e2e._fixture.time",
            SimpleNamespace(monotonic=lambda: next(ticks), sleep=sleeps.append),
        )

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            if request.url.path.endswith("/projects/"):
                if failure == "create":
                    raise httpx.ReadTimeout("private transport details")
                created.update(json.loads(request.content), uuid=PROJECT)
                return httpx.Response(201, json=created)
            if request.url.path.endswith("/tables/"):
                days = json.loads(request.content)["settings"]["max_future_days"]
                assert type(days) is int and days >= 0  # The live API rejects null.
                latest = max(datetime.fromisoformat(row["synth_stamp"]) for row in fixture["rows"])
                assert datetime.now(UTC) + timedelta(days=days) >= latest.replace(tzinfo=UTC)
                return httpx.Response(201, json={"uuid": TABLE})
            if request.url.path == "/ingest/event" and failure == "ingest":
                return httpx.Response(500)
            if request.url.path == "/ingest/event":
                assert sleeps == [60]  # Wait for configuration before the single write.
            return httpx.Response(200, json={})
        assert request.url.path.endswith(f"/projects/{PROJECT}/")
        if request.method == "DELETE":
            if failure in ("delete", "both"):
                return httpx.Response(503)
            if failure == "pending":
                return httpx.Response(202)
            created.clear()
            return httpx.Response(204)
        if not created:
            return httpx.Response(404)
        return httpx.Response(
            200, json=dict(created, description="changed") if failure == "ownership" else created
        )

    with httpx.Client(
        base_url="https://fixture.invalid", transport=httpx.MockTransport(handle)
    ) as api:

        def run():
            with provision(api, ORG, None, fixture) as name:
                assert name.startswith("mcp_fixture_")
                if failure in ("body", "both"):
                    raise FixtureError("reference mismatch")

        if failure:
            with pytest.raises(FixtureError) as exc:
                run()
            if failure == "both":
                assert "HTTP 503" in str(exc.value)
                assert exc.value.__notes__ == ["Original fixture failure: reference mismatch"]
        else:
            run()
    methods = [method for method, _ in calls]
    assert methods.count("DELETE") == (0 if failure in ("create", "ownership") else 1)
    assert sum(path == "/ingest/event" for _, path in calls) <= 1
    assert not any(method == "GET" and path.endswith("/projects/") for method, path in calls)
    if failure == "create":
        assert methods == ["POST"]  # Never guess the UUID after an ambiguous create.
    diagnostic = capsys.readouterr().err
    assert ("Fixture recovery:" in diagnostic) == (
        failure in ("create", "ownership", "delete", "pending", "both")
    )
    assert "private transport details" not in diagnostic


@pytest.mark.parametrize("transport_error", [False, True])
def test_request_failure_category_without_private_details(transport_error):
    def handle(req):
        if transport_error:
            raise httpx.ReadTimeout("private transport details")
        return httpx.Response(200, text="private non-JSON response")

    with httpx.Client(
        base_url="https://fixture.invalid", transport=httpx.MockTransport(handle)
    ) as api:
        with pytest.raises(FixtureError) as exc:
            request(api, "GET", "/resource")
    assert ("ReadTimeout" if transport_error else "JSONDecodeError") in str(exc.value)
    assert "private" not in str(exc.value)


def test_reference_results_match_synthetic_rows(fixture):
    # SQLite independently checks the aggregates; live Hydrolix dialect support
    # is covered only by the opt-in test. Substitute the one hour-bucket function.
    db = sqlite3.connect(":memory:")
    try:
        db.create_function("toDateTime", 2, lambda stamp, zone: stamp)
        db.execute(
            "CREATE TABLE parcel_checks (synth_stamp, synth_lane, synth_octets, synth_fault, synth_delay_ms)"
        )
        db.executemany(
            "INSERT INTO parcel_checks VALUES (?, ?, ?, ?, ?)",
            [tuple(row[column["name"]] for column in fixture["schema"]) for row in fixture["rows"]],
        )
        for reference in fixture["references"]:
            sql = (
                reference["sql"]
                .replace("{project}.", "")
                .replace(
                    "toStartOfInterval(synth_stamp, INTERVAL 1 HOUR)",
                    "strftime('%Y-%m-%d %H:00:00', synth_stamp)",
                )
            )
            cursor = db.execute(sql)
            assert_result(
                {
                    "columns": [col[0] for col in cursor.description],
                    "rows": [list(row) for row in cursor],
                    "truncated": False,
                },
                reference["expected"],
            )
    finally:
        db.close()


def result(payload, gateway=False):
    return SimpleNamespace(
        is_error=False,
        structured_content=None if gateway else payload,
        content=[SimpleNamespace(type="text", text=json.dumps(payload))],
    )


def query_client(replies, name="run_select_query"):
    return SimpleNamespace(
        list_tools=AsyncMock(return_value=[SimpleNamespace(name=name)]),
        call_tool=AsyncMock(side_effect=replies),
    )


@pytest.mark.parametrize("mismatch", [False, True])
@pytest.mark.parametrize("gateway", [False, True])
async def test_references_run_once_after_visibility(fixture, mismatch, gateway):
    payloads = [{"rows": [[15]]}] + [
        dict(ref["expected"], truncated=False) for ref in fixture["references"]
    ]
    if mismatch:
        payloads[1]["rows"] = []
    name = "core.run_select_query" if gateway else "run_select_query"
    client = query_client([result(payload, gateway) for payload in payloads], name)
    if mismatch:
        with pytest.raises(FixtureError, match="row count"):
            await verify_references(client, fixture, NAME)
        assert client.call_tool.await_count == 2  # No visibility retry of a real mismatch.
    else:
        await verify_references(client, fixture, NAME)
        assert client.call_tool.await_count == 4
    assert all(
        call.args[0] == name and f"FROM {NAME}.parcel_checks" in call.args[1]["query"]
        for call in client.call_tool.await_args_list
    )


async def test_visibility_is_bounded(fixture):
    client = query_client(None)
    client.call_tool.return_value = result({"rows": [[0]]})
    with pytest.raises(FixtureError, match="visibility timed out"):
        await verify_references(client, fixture, NAME, timeout=0.01)


@pytest.mark.parametrize("names", [[], ["a.run_select_query", "b.run_select_query"]])
async def test_query_tool_must_be_unambiguous(fixture, names):
    client = query_client([])
    client.list_tools.return_value = [SimpleNamespace(name=name) for name in names]
    with pytest.raises(FixtureError, match="exactly one"):
        await verify_references(client, fixture, NAME)
    client.call_tool.assert_not_called()


def test_invalid_gateway_payload_is_not_accepted():
    response = result({}, gateway=True)
    response.content[0].text = "not JSON"
    with pytest.raises(FixtureError, match="valid JSON"):
        query_payload(response)


@pytest.mark.parametrize("offset", [0, 1])
def test_epoch_timestamp_preserves_exact_reference_instant(fixture, offset):
    expected = fixture["references"][0]["expected"]
    rows = [list(row) for row in expected["rows"]]
    for row in rows:
        row[0] = datetime.fromisoformat(row[0]).replace(tzinfo=UTC).timestamp() + offset
    payload = dict(expected, rows=rows, truncated=False)
    if offset:
        with pytest.raises(FixtureError, match="values/order"):
            assert_result(payload, expected)
    else:
        assert_result(payload, expected)


async def test_default_run_skips_before_requesting_harness(monkeypatch):
    monkeypatch.delenv("MCP_HYDROLIX_E2E_FIXTURE_SMOKE", raising=False)
    with pytest.raises(pytest.skip.Exception):
        await run_live_test(SimpleNamespace())
