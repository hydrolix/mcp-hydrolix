"""Provision only an owned synthetic project; retain a journal if cleanup is uncertain."""

import asyncio
import json
import math
import re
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


def validate_target(cfg, env):
    """Run before requesting any fixture that builds images or changes the cluster."""
    if cfg.operator_image:
        raise FixtureError("Fixture smoke does not allow an operator override")
    if not cfg.namespace or not cfg.cluster_name:
        raise FixtureError("Set MCP_HYDROLIX_E2E_NAMESPACE and MCP_HYDROLIX_E2E_CLUSTER_NAME")
    if env.get("MCP_HYDROLIX_E2E_FIXTURE_ACK") != cfg.cluster_name:
        raise FixtureError("Set MCP_HYDROLIX_E2E_FIXTURE_ACK to the intended test cluster name")
    org = resource_id(env.get("MCP_HYDROLIX_E2E_FIXTURE_ORG"))
    customer = env.get("MCP_HYDROLIX_E2E_FIXTURE_CUSTOMER")
    return org, resource_id(customer) if customer else None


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


class API:
    def __init__(self, host, token, *, transport=None):
        self.client = httpx.Client(
            base_url=f"https://{host}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=20,
            follow_redirects=False,
            transport=transport,
        )

    def request(self, method, path, *, missing_ok=False, **kwargs):
        try:
            response = self.client.request(method, path, **kwargs)
        except httpx.HTTPError:
            raise FixtureError(f"Hydrolix {method} failed or timed out") from None
        if missing_ok and response.status_code == 404:
            return None
        if not 200 <= response.status_code < 300:
            raise FixtureError(f"Hydrolix {method} returned HTTP {response.status_code}")
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            raise FixtureError("Hydrolix returned invalid JSON") from None

    def projects(self, path):
        # Bound pagination; never send bearer tokens to server-supplied URLs.
        projects = []
        for page in range(1, 11):
            data = self.request("GET", path, params={"page": page, "page_size": 100})
            if isinstance(data, list):
                return projects + data
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                raise FixtureError("Unexpected project-list response")
            projects.extend(data["results"])
            if not data.get("next"):
                return projects
        raise FixtureError("Project-list pagination exceeded ten pages")


@contextmanager
def provision(api, org, customer, fixture, recovery_dir):
    """Never retry writes; check exact name and owner marker before deletion."""
    path = f"/config/v1/orgs/{resource_id(org)}/projects/"
    owner = uuid.uuid4().hex
    project = "mcp_fixture_" + owner
    marker = f"mcp-hydrolix synthetic fixture owner={owner}"
    if any(p.get("name", "").lower() == project for p in api.projects(path)):
        raise FixtureError("Generated project already exists; refusing to adopt it")
    recovery_dir.mkdir(parents=True, exist_ok=True)
    journal = recovery_dir / f"{project}.json"
    state = {"host": api.client.base_url.host, "path": path, "name": project, "description": marker}
    # Persist intent before POST, without credentials; retain on uncertain cleanup.
    with journal.open("x") as output:
        journal.chmod(0o600)
        output.write(json.dumps(state))
    project_id = None
    try:
        body = {"name": project, "description": marker}
        if customer:
            body["customer"] = resource_id(customer)
        created = api.request("POST", path, json=body)
        project_id = resource_id(created["uuid"])
        state["project_uuid"] = project_id
        journal.write_text(json.dumps(state))
        table_path = f"{path}{project_id}/tables/"
        table = api.request(
            "POST",
            table_path,
            json={
                "name": fixture["table"],
                "description": marker,
                "settings": {
                    "max_future_days": None,  # The synthetic timestamps are in 2031.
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
        table_id = resource_id(table["uuid"])
        api.request("POST", f"{table_path}{table_id}/transforms/", json=transform_for(fixture))
        api.request(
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
        try:
            if project_id is None:
                matches = [
                    p
                    for p in api.projects(path)
                    if p.get("name") == project and p.get("description") == marker
                ]
                if len(matches) != 1:
                    raise FixtureError("Project creation outcome remains unknown")
                project_id = resource_id(matches[0]["uuid"])
            owned_path = f"{path}{project_id}/"
            current = api.request("GET", owned_path, missing_ok=True)
            if current is not None:
                if current.get("name") != project or current.get("description") != marker:
                    raise FixtureError("Project ownership changed; refusing deletion")
                api.request("DELETE", owned_path, missing_ok=True)
                deadline = time.monotonic() + 30
                while api.request("GET", owned_path, missing_ok=True) is not None:
                    if time.monotonic() >= deadline:
                        raise FixtureError("Project deletion did not complete")
                    time.sleep(1)
            journal.unlink()
        except Exception:
            raise FixtureError(f"Fixture cleanup failed; recovery record: {journal}") from None


def _same_cell(actual, expected, tolerance):
    if type(expected) in (int, float):
        return (
            type(actual) in (int, float)
            and math.isfinite(actual)
            and math.isclose(actual, expected, rel_tol=0, abs_tol=tolerance)
        )
    if isinstance(expected, str) and re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", expected):
        try:
            stamp = datetime.fromisoformat(actual)
            if stamp.tzinfo:
                stamp = stamp.astimezone(UTC).replace(tzinfo=None)
            return stamp == datetime.fromisoformat(expected)
        except (ValueError, TypeError):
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


async def verify_references(client, fixture, project, timeout=180):
    """Retry only reads for visibility, within one overall timeout."""
    if not re.fullmatch(r"mcp_fixture_[a-f0-9]{32}", project):
        raise FixtureError("Expected an owned synthetic project name")
    try:
        async with asyncio.timeout(timeout):
            while True:
                try:
                    for reference in fixture["references"]:
                        result = await client.call_tool(
                            "run_select_query",
                            {
                                "query": reference["sql"].format(project=project),
                                "purpose": "Verify an isolated synthetic fixture",
                            },
                            raise_on_error=False,
                        )
                        if result.is_error:
                            raise FixtureError("Reference MCP call failed")
                        assert_result(result.structured_content, reference["expected"])
                    return
                except FixtureError:
                    await asyncio.sleep(2)
    except TimeoutError:
        raise FixtureError("Reference verification timed out") from None
