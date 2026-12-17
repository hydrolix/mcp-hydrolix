"""Explicitly opt in: provisions and deletes a new synthetic Hydrolix project."""

import os
from pathlib import Path

import pytest

from tests.e2e._fixture import API, load_fixture, provision, validate_target, verify_references
from tests.e2e._mcp_client import make_client


@pytest.mark.end_to_end
async def test_synthetic_fixture_queries(request):
    # Do not even request the deployment fixtures until the opt-in and target
    # checks pass. A normal E2E run must not provision anything.
    if os.environ.get("MCP_HYDROLIX_E2E_FIXTURE_SMOKE") != "1":
        pytest.skip("Set MCP_HYDROLIX_E2E_FIXTURE_SMOKE=1 to provision synthetic data")
    cfg = request.getfixturevalue("_e2e_env_guard")
    org, customer = validate_target(cfg, os.environ)
    fixture = load_fixture()
    state = request.getfixturevalue("mcp_ready")
    token = request.getfixturevalue("bearer_token")
    api = API(state.hydrolix_host, token)
    # Persist beyond pytest's temporary-directory retention for crash recovery.
    recovery_dir = Path.home() / ".cache" / "mcp-hydrolix-e2e" / "fixtures"
    try:
        with provision(api, org, customer, fixture, recovery_dir) as project:
            async with make_client(state.hydrolix_host, token, timeout=20) as client:
                await verify_references(client, fixture, project)
    finally:
        api.client.close()
