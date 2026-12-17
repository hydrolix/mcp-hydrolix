"""Offline safety and reference-result checks; no credentials or cluster required."""

import copy
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.e2e._fixture import (
    API,
    FixtureError,
    assert_result,
    load_fixture,
    provision,
    validate_target,
    verify_references,
)
from tests.e2e.test_fixture_queries import test_synthetic_fixture_queries as run_live_test

ORG = "00000000-0000-0000-0000-000000000001"
PROJECT = "00000000-0000-0000-0000-000000000002"
TABLE = "00000000-0000-0000-0000-000000000003"
NAME = "mcp_fixture_" + "a" * 32


@pytest.fixture
def fixture():
    return load_fixture()


@pytest.mark.parametrize(
    "mode",
    [
        "success",
        "ingest_failure",
        "lost_create",
        "changed_owner",
        "unknown_create",
        "delete_failure",
    ],
)
def test_owned_cleanup_and_uncertain_creation(fixture, tmp_path, mode):
    stored = None
    calls = []

    def handle(request):
        nonlocal stored
        calls.append((request.method, request.url.path))
        path = request.url.path
        if request.method == "GET":
            if path.endswith("/projects/"):
                return httpx.Response(200, json=[stored] if stored else [])
            if stored is None:
                return httpx.Response(404)
            current = dict(stored)
            if mode == "changed_owner":
                current["description"] = "different owner"
            return httpx.Response(200, json=current)
        if request.method == "DELETE":
            if mode == "delete_failure":
                return httpx.Response(503)
            stored = None
            return httpx.Response(204)
        body = json.loads(request.content)
        if path.endswith("/projects/"):
            journals = list(tmp_path.glob("*.json"))
            assert len(journals) == 1  # Intent exists before mutation.
            assert journals[0].stat().st_mode & 0o777 == 0o600
            stored = dict(body, uuid=PROJECT)
            if mode in ("lost_create", "unknown_create"):
                if mode == "unknown_create":
                    stored = None
                raise httpx.ReadTimeout("private response details")
            return httpx.Response(201, json=stored)
        if path.endswith("/tables/"):
            assert body["settings"]["max_future_days"] is None
            return httpx.Response(201, json={"uuid": TABLE})
        if path.endswith("/transforms/"):
            columns = body["settings"]["output_columns"]
            assert columns[0]["datatype"]["primary"] is True
            assert columns[-1]["datatype"]["denullify"] is False
        if path == "/ingest/event":
            assert len(body) == 15
            assert all(row["synth_stamp"].endswith(" UTC") for row in body)
            assert request.headers["X-Hdx-Table"] == stored["name"] + ".parcel_checks"
            if mode == "ingest_failure":
                return httpx.Response(500, text="private response details")
        return httpx.Response(200, json={})

    api = API("fixture.invalid", "test-token", transport=httpx.MockTransport(handle))
    try:

        def run():
            with provision(api, ORG, None, fixture, tmp_path) as name:
                assert name.startswith("mcp_fixture_")

        if mode == "success":
            run()
        else:
            with pytest.raises(FixtureError) as error:
                run()
            assert "private response details" not in str(error.value)
        uncertain = mode in ("changed_owner", "unknown_create", "delete_failure")
        assert bool(list(tmp_path.glob("*.json"))) == uncertain
        assert sum(method == "DELETE" for method, _ in calls) == (
            0 if mode in ("changed_owner", "unknown_create") else 1
        )
        assert sum(method == "POST" and path == "/ingest/event" for method, path in calls) <= 1
        assert sum(method == "POST" and path.endswith("/projects/") for method, path in calls) == 1
    finally:
        api.client.close()


def test_project_pagination_is_bounded_and_does_not_follow_foreign_urls():
    calls = []

    def handle(request):
        assert request.url.host == "fixture.invalid"
        calls.append(request)
        return httpx.Response(200, json={"results": [], "next": "https://elsewhere.invalid/"})

    api = API("fixture.invalid", "test-token", transport=httpx.MockTransport(handle))
    try:
        with pytest.raises(FixtureError, match="ten pages"):
            api.projects("/projects/")
        assert len(calls) == 10
    finally:
        api.client.close()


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


@pytest.mark.parametrize("defect", ["truncated", "columns", "order", "missing", "nan", "boolean"])
def test_result_mismatches_fail(fixture, defect):
    expected = fixture["references"][0]["expected"]
    payload = dict(copy.deepcopy(expected), truncated=False)
    if defect == "truncated":
        payload["truncated"] = True
    elif defect == "columns":
        payload["columns"].reverse()
    elif defect == "order":
        payload["rows"].reverse()
    elif defect == "missing":
        payload["rows"].pop()
    else:
        payload["rows"][0][1] = float("nan") if defect == "nan" else True
    with pytest.raises(FixtureError):
        assert_result(payload, expected)


async def test_remote_queries_bind_only_owned_project(fixture):
    client = SimpleNamespace(
        call_tool=AsyncMock(
            side_effect=[
                SimpleNamespace(
                    is_error=False, structured_content=dict(ref["expected"], truncated=False)
                )
                for ref in fixture["references"]
            ]
        )
    )
    await verify_references(client, fixture, NAME)
    assert client.call_tool.await_count == 3
    for call in client.call_tool.await_args_list:
        assert call.args[0] == "run_select_query"
        assert f"FROM {NAME}.parcel_checks" in call.args[1]["query"]
    with pytest.raises(FixtureError, match="owned synthetic"):
        await verify_references(client, fixture, "unrelated_project")


async def test_visibility_retry_has_deadline(fixture):
    client = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(is_error=True)))
    with pytest.raises(FixtureError, match="timed out"):
        await verify_references(client, fixture, NAME, timeout=0.01)


async def test_default_run_does_not_request_harness(monkeypatch):
    monkeypatch.delenv("MCP_HYDROLIX_E2E_FIXTURE_SMOKE", raising=False)
    with pytest.raises(pytest.skip.Exception):
        await run_live_test(SimpleNamespace())


@pytest.mark.parametrize("defect", ["operator", "namespace", "cluster", "ack", "org"])
async def test_preconditions_fail_before_deployment(monkeypatch, defect):
    monkeypatch.setenv("MCP_HYDROLIX_E2E_FIXTURE_SMOKE", "1")
    cfg = SimpleNamespace(operator_image=None, namespace="test", cluster_name="test")
    monkeypatch.setenv("MCP_HYDROLIX_E2E_FIXTURE_ACK", "test")
    monkeypatch.setenv("MCP_HYDROLIX_E2E_FIXTURE_ORG", ORG)
    if defect == "operator":
        cfg.operator_image = "operator:override"
    elif defect in ("namespace", "cluster"):
        setattr(cfg, "namespace" if defect == "namespace" else "cluster_name", None)
    else:
        monkeypatch.setenv("MCP_HYDROLIX_E2E_FIXTURE_" + defect.upper(), "invalid")

    def getfixturevalue(name):
        assert name == "_e2e_env_guard", "Must fail before requesting deployment fixtures"
        return cfg

    with pytest.raises(FixtureError):
        await run_live_test(SimpleNamespace(getfixturevalue=getfixturevalue))


def test_valid_target_requires_explicit_org():
    cfg = SimpleNamespace(operator_image=None, namespace="test", cluster_name="test")
    assert validate_target(
        cfg, {"MCP_HYDROLIX_E2E_FIXTURE_ACK": "test", "MCP_HYDROLIX_E2E_FIXTURE_ORG": ORG}
    ) == (ORG, None)
