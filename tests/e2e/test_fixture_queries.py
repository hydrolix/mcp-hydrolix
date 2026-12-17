"""Explicitly opt in: provisions and deletes a new synthetic Hydrolix project."""

import os

import httpx
import pytest

from tests.e2e._fixture import load_fixture, provision, resource_id, verify_references
from tests.e2e._mcp_client import make_client


@pytest.mark.end_to_end
async def test_synthetic_fixture_queries(request):
    if os.environ.get("MCP_HYDROLIX_E2E_FIXTURE_SMOKE") != "1":
        pytest.skip("Set MCP_HYDROLIX_E2E_FIXTURE_SMOKE=1 to provision synthetic data")
    request.getfixturevalue("_e2e_env_guard")
    org = resource_id(os.environ.get("MCP_HYDROLIX_E2E_FIXTURE_ORG"))
    customer = os.environ.get("MCP_HYDROLIX_E2E_FIXTURE_CUSTOMER")
    fixture = load_fixture()
    state = request.getfixturevalue("mcp_ready")
    token = request.getfixturevalue("bearer_token")
    with httpx.Client(
        base_url=f"https://{state.hydrolix_host}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    ) as api:
        with provision(api, org, customer, fixture) as project:
            async with make_client(state.hydrolix_host, token, timeout=20) as client:
                await verify_references(client, fixture, project)
