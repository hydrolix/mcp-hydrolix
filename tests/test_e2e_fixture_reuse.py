"""Matching-image reuse is scoped to the explicitly selected fixture smoke."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.e2e import conftest as harness


@pytest.mark.parametrize(
    "case",
    ["reuse", "readiness_failure", "other_test", "no_opt_in", "build", "no_tag", "different_image"],
)
def test_fixture_image_reuse_preserves_harness_guards(monkeypatch, tmp_path, case):
    cfg = SimpleNamespace(
        skip_build=case != "build",
        image_override="fixture-image",
        image_tag_override=None if case == "no_tag" else "test",
        operator_image=None,
        kubeconfig=None,
        kube_context="test-context",
        namespace="test-namespace",
        cluster_name="test-cluster",
        deployment_name="mcp-hydrolix",
        hydrolix_url_override="https://fixture.invalid",
        ready_timeout=10,
    )
    monkeypatch.setenv("MCP_HYDROLIX_E2E_FIXTURE_SMOKE", "0" if case == "no_opt_in" else "1")
    items = [SimpleNamespace(path=Path(harness.__file__).with_name("test_fixture_queries.py"))]
    if case == "other_test":
        items.append(SimpleNamespace(path=Path(harness.__file__).with_name("test_smoke.py")))
    original = {"mcp-hydrolix": {"resources": {"requests": {"cpu": "1"}}}}
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text("{}")
    mocks = {}
    returns = {
        "discover_kube_context": SimpleNamespace(namespace=cfg.namespace),
        "make_clients": SimpleNamespace(custom=object()),
        "read_cr": {"spec": {"containers": original}},
        "_idempotent_precleanup": original,
        "snapshot_path_for": snapshot,
        "read_deployment_generation": 7,
        "read_deployment_image": "other:test"
        if case == "different_image"
        else "fixture-image:test",
    }
    for name in (
        *returns,
        "assert_mcp_enabled",
        "acquire_advisory_lock",
        "release_advisory_lock",
        "write_snapshot",
        "apply_image_override",
        "restore_containers",
        "wait_for_rollout",
        "assert_pod_image",
        "wait_for_endpoint_ready",
    ):
        mocks[name] = Mock(return_value=returns.get(name))
        monkeypatch.setattr(harness, name, mocks[name])
    lifecycle = harness.cluster_state.__wrapped__(
        cfg, None, ("fixture-image", "test"), SimpleNamespace(session=SimpleNamespace(items=items))
    )
    state = next(lifecycle)
    reuse = case in ("reuse", "readiness_failure")
    assert state.pre_patch_deployment_generation == (None if reuse else 7)
    mocks["acquire_advisory_lock"].assert_called_once()
    mocks["write_snapshot"].assert_called_once_with(snapshot, state.ctx, original)
    try:
        if case == "readiness_failure":
            mocks["wait_for_endpoint_ready"].side_effect = TimeoutError("not ready")
            with pytest.raises(TimeoutError):
                harness.mcp_ready.__wrapped__(cfg, state, "test-token")
        else:
            assert harness.mcp_ready.__wrapped__(cfg, state, "test-token") is state
    finally:
        lifecycle.close()
    assert mocks["wait_for_rollout"].call_args.kwargs["expected_image"] == "fixture-image:test"
    mocks["assert_pod_image"].assert_called_once()
    mocks["wait_for_endpoint_ready"].assert_called_once_with(
        "fixture.invalid", "test-token", timeout=10
    )
    for name in ("_idempotent_precleanup", "apply_image_override", "restore_containers"):
        assert mocks[name].call_count == (0 if reuse else 1)
    if not reuse:
        assert mocks["restore_containers"].call_args.args[-1] is original
    mocks["release_advisory_lock"].assert_called_once()
    assert not snapshot.exists()
