"""Small helpers for the opt-in synthetic fixture smoke test."""

import asyncio
import json
import math
import re
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx

FIXTURE = Path(__file__).with_name("fixtures") / "parcel_checks.json"


class FixtureError(RuntimeError):
    """Diagnostics exclude response bodies, credentials and headers."""


def resource_id(value):
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        raise FixtureError("Expected an explicit resource UUID") from None


def load_fixture():
    fixture = json.loads(FIXTURE.read_text())
    if fixture.get("synthetic") is not True or len(fixture["references"]) != 3:
        raise FixtureError("Expected a synthetic fixture and three reference queries")
    for reference in fixture["references"]:
        reference["sql"] = (FIXTURE.parent / reference["file"]).read_text()
    return fixture


def transform_for(fixture):
    types = {
        "DateTime": "datetime",
        "String": "string",
        "UInt64": "uint64",
        "UInt8": "uint8",
        "Nullable(Float64)": "double",
    }
    columns = []
    for column in fixture["schema"]:
        datatype = {
            "type": types[column["type"]],
            "source": {"from_input_field": column["name"]},
            "denullify": not column["nullable"],
        }
        if column["type"] == "DateTime":
            datatype.update(primary=True, format="2006-01-02 15:04:05 MST")
        columns.append({"name": column["name"], "datatype": datatype})
    return {
        "name": "synthetic_fixture",
        "type": "json",
        "settings": {
            "is_default": True,
            "compression": "none",
            "format_details": {},
            "output_columns": columns,
        },
    }


def request(api, method, path, *, missing_ok=False, **kwargs):
    try:
        response = api.request(method, path, **kwargs)
        if missing_ok and response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json() if response.content else None
    except httpx.HTTPStatusError as exc:
        raise FixtureError(
            f"Hydrolix {method} returned HTTP {exc.response.status_code} at {path}"
        ) from None
    except (httpx.HTTPError, ValueError) as exc:
        raise FixtureError(f"Hydrolix {method} {type(exc).__name__} at {path}") from None


@contextmanager
def provision(api, org, customer, fixture):
    latest = max(datetime.fromisoformat(row["synth_stamp"]) for row in fixture["rows"])
    future_days = max(
        0, math.ceil((latest.replace(tzinfo=UTC) - datetime.now(UTC)).total_seconds() / 86400)
    )
    path = f"/config/v1/orgs/{resource_id(org)}/projects/"
    project = "mcp_fixture_" + uuid.uuid4().hex
    body = {"name": project, "description": f"Synthetic MCP fixture {project}"}
    if customer:
        body["customer"] = resource_id(customer)
    project_id = None
    try:
        created = request(api, "POST", path, json=body)
        project_id = resource_id(created["uuid"])
        table_path = f"{path}{project_id}/tables/"
        table = request(
            api,
            "POST",
            table_path,
            json={
                "name": fixture["table"],
                "settings": {
                    "max_future_days": future_days,  # The API rejects null; zero rejects future rows.
                    "merge": {"enabled": False},
                    "stream": {
                        "hot_data_max_open_seconds": 5,
                        "hot_data_max_idle_seconds": 1,
                        "cold_data_max_open_seconds": 5,
                        "cold_data_max_idle_seconds": 1,
                    },
                },
            },
        )
        request(
            api,
            "POST",
            f"{table_path}{resource_id(table['uuid'])}/transforms/",
            json=transform_for(fixture),
        )
        # Allow the documented minute for ingest configuration propagation.
        # Never retry an ingest write: an uncertain response could duplicate rows.
        time.sleep(60)
        request(
            api,
            "POST",
            "/ingest/event",
            json=[dict(row, synth_stamp=row["synth_stamp"] + " UTC") for row in fixture["rows"]],
            headers={
                "X-Hdx-Table": f"{project}.{fixture['table']}",
                "X-Hdx-Transform": "synthetic_fixture",
            },
        )
        yield project
    finally:
        original_failure = sys.exception()
        # A lost create response does not authorize searching for or deleting
        # another resource. Keep this diagnostic private for manual recovery.
        recovery = (
            f"Fixture recovery: host={api.base_url.host} org={org} "
            f"name={project} uuid={project_id or 'unknown'} owner={body['description']}"
        )
        if project_id is None:
            print(recovery, file=sys.stderr)
        else:
            try:
                owned_path = f"{path}{project_id}/"
                current = request(api, "GET", owned_path, missing_ok=True)
                if current is not None:
                    if any(current.get(key) != body[key] for key in ("name", "description")):
                        raise FixtureError("Project ownership changed; refusing deletion")
                    request(api, "DELETE", owned_path, missing_ok=True)
                    deadline = time.monotonic() + 30
                    while request(api, "GET", owned_path, missing_ok=True) is not None:
                        if time.monotonic() >= deadline:
                            raise FixtureError("Project deletion did not complete")
                        time.sleep(1)
            except Exception as cleanup_failure:
                print(recovery, file=sys.stderr)
                if original_failure is not None:
                    detail = (
                        str(original_failure)
                        if isinstance(original_failure, FixtureError)
                        else type(original_failure).__name__
                    )
                    cleanup_failure.add_note(f"Original fixture failure: {detail}")
                raise


def _same_cell(actual, expected, tolerance):
    if type(expected) in (int, float):
        return (
            type(actual) in (int, float)
            and math.isfinite(actual)
            and math.isclose(actual, expected, rel_tol=0, abs_tol=tolerance)
        )
    if isinstance(expected, str) and re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", expected):
        try:
            stamp = (
                datetime.fromtimestamp(actual, UTC)
                if type(actual) in (int, float)
                else datetime.fromisoformat(actual)
            )
            if stamp.tzinfo:
                stamp = stamp.astimezone(UTC).replace(tzinfo=None)
            return stamp == datetime.fromisoformat(expected)
        except (ValueError, TypeError, OverflowError, OSError):
            return False
    return actual == expected


def assert_result(payload, expected):
    if (
        not isinstance(payload, dict)
        or payload.get("truncated") is not False
        or (payload.get("columns") != expected["columns"])
    ):
        raise FixtureError("Reference result columns/truncation do not match")
    rows = payload.get("rows")
    if not isinstance(rows, list) or len(rows) != len(expected["rows"]):
        raise FixtureError("Reference result row count does not match")
    for actual, wanted in zip(rows, expected["rows"]):
        if (
            not isinstance(actual, list)
            or len(actual) != len(wanted)
            or not all(
                _same_cell(a, b, expected["numericAbsoluteTolerance"])
                for a, b in zip(actual, wanted)
            )
        ):
            raise FixtureError("Reference result values/order do not match")


def query_payload(result):
    if result.structured_content is not None:
        return result.structured_content
    # Gateways may preserve the JSON text while omitting structuredContent.
    if len(result.content) == 1 and result.content[0].type == "text":
        try:
            return json.loads(result.content[0].text)
        except ValueError:
            pass
    raise FixtureError("Query result has no valid JSON payload")


async def verify_references(client, fixture, project, timeout=180):
    """Wait for ingestion, then assert each reference exactly once."""
    tools = [
        tool.name
        for tool in await client.list_tools()
        if tool.name == "run_select_query" or tool.name.endswith(".run_select_query")
    ]
    if len(tools) != 1:
        raise FixtureError("Expected exactly one advertised run_select_query tool")
    query_tool = tools[0]
    stamps = [row["synth_stamp"] for row in fixture["rows"]]
    query = (
        f"SELECT count(*) AS fixture_rows FROM {project}.{fixture['table']} "
        f"WHERE synth_stamp >= toDateTime('{min(stamps)}', 'UTC') "
        f"AND synth_stamp <= toDateTime('{max(stamps)}', 'UTC')"
    )
    try:
        async with asyncio.timeout(timeout):
            while True:
                result = await client.call_tool(
                    query_tool,
                    {"query": query, "purpose": "Wait for synthetic fixture ingestion"},
                    raise_on_error=False,
                )
                if not result.is_error:
                    rows = query_payload(result)["rows"]
                    count = rows[0][0]
                    if count > len(fixture["rows"]):
                        raise FixtureError("Fixture has unexpected extra rows")
                    if count == len(fixture["rows"]):
                        break
                await asyncio.sleep(2)
    except TimeoutError:
        raise FixtureError("Fixture ingestion visibility timed out") from None
    for reference in fixture["references"]:
        result = await client.call_tool(
            query_tool,
            {
                "query": reference["sql"].format(project=project),
                "purpose": "Verify an isolated synthetic fixture",
            },
        )
        assert_result(query_payload(result), reference["expected"])
