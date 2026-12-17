# End-to-end smoke suite

This suite deploys the local working tree's `mcp-hydrolix` to an existing Hydrolix
Kubernetes cluster and exercises each of the four MCP tools against the running
pod through the cluster ingress. It validates **environmental integration** —
container config, ingress auth, ClickHouse reachability from the pod — not deep
business logic.

The MCP protocol layer (initialize handshake, SSE framing, JSON-RPC envelopes)
is exercised through `fastmcp.Client` — the canonical client from the same
library the server is built on, so client/server parity is by construction.
Only the auth-401 test still uses raw `httpx`, because the 401 signal is
clearer at the HTTP layer than as a wrapped fastmcp exception.

It is excluded from default test runs and from the pre-push hook. Four
independent guards are in place:

1. The `end_to_end` pytest marker (registered in `pyproject.toml`).
2. The pre-push hook in `.pre-commit-config.yaml` filters with
   `-m "not integration_clickhouse and not end_to_end"`.
3. CI runs `uv run pytest -m "not end_to_end"` until secrets are populated.
4. A session-scoped env-file guard in `conftest.py` skips the entire suite when
   `.env.e2e` is absent (the default state after clone).

## Prerequisites

- Working `kubectl` access to a Hydrolix cluster with `spec.mcp_hydrolix.enabled = true`.
- A Docker daemon (only when building locally; see *skip build* below).
- `HYDROLIX_USER` and `HYDROLIX_PASSWORD` for an account that can call
  `/config/v1/login` and run queries against the cluster.
- `MCP_HYDROLIX_E2E_KUBE_CONTEXT` naming the kubectl context to use. The
  suite never falls back to your default context.

## One-time setup

```bash
cp .env.e2e.example .env.e2e
$EDITOR .env.e2e   # fill in HYDROLIX_USER, HYDROLIX_PASSWORD, MCP_HYDROLIX_E2E_KUBE_CONTEXT
```

Existing `inno2.env.private` already holds these credentials and is gitignored
under the same pattern; you can copy values from it.

## Default flow (zero config beyond credentials)

```bash
uv run pytest -m end_to_end tests/e2e/
```

This will:

1. Build the local working tree into a Docker image.
2. Push it to `ttl.sh/mcp-hydrolix-e2e-<user>-<branch>-<shortsha>[-dirty]-<epoch>:10m`.
   ttl.sh requires no auth and TTLs the image after ten minutes.
3. Annotate the CR with an advisory lock so concurrent runs against the same
   cluster fail fast instead of stomping each other.
4. Snapshot the current `spec.containers` value on the
   `hydrolixclusters.hydrolix.io` CR (typically null/absent) to
   `~/.cache/mcp-hydrolix-e2e/<cluster>-<ns>-<ts>.json`. The full
   `spec.containers` map is captured so any sibling container entries are
   restored faithfully.
5. JSON-merge-patch `spec.containers.mcp-hydrolix = {image, tag}` so the
   operator restarts the Deployment with our image.
6. Wait up to `MCP_HYDROLIX_E2E_READY_TIMEOUT` seconds for the rollout.
   The check requires `unavailable_replicas == 0` in addition to the usual
   ready/updated replica counts, so the suite will time out (rather than
   silently test old pods) when the new image fails its readiness or
   liveness probe.
7. Verify that every pod backing the Deployment is running the expected
   image. This catches edge cases where Deployment status counters look
   healthy but k8s never cut traffic from old pods to new ones.
8. Log in via `POST https://<cluster-host>/config/v1/login` for a bearer token
   (the host is derived from `HYDROLIX_URL` or the CR's `spec.hydrolix_url`).
9. Run the smoke tests over `/mcp`.
10. Restore the snapshotted CR state and drop the advisory lock — even on
    failure or interrupt.

## Opt-in synthetic fixture queries

`test_fixture_queries.py` creates one fresh `mcp_fixture_<uuid>` project, ingests
15 invented parcel inspections, and checks three queries through remote MCP:
hourly payload rates, mean delays with nulls/ties, and lane fault percentages.
It deletes only its own project after checking its name and ownership marker.
Writes are never retried; query visibility retries have a 180-second deadline.
Uncertain cleanup retains a credential-free recovery record under
`~/.cache/mcp-hydrolix-e2e/fixtures/`; inspect that record before manual recovery.

Use an authorized test cluster and an account allowed to create/delete projects,
tables and transforms, ingest, and query. In the E2E env file, explicitly set
`MCP_HYDROLIX_E2E_NAMESPACE`, `MCP_HYDROLIX_E2E_CLUSTER_NAME`,
`MCP_HYDROLIX_E2E_FIXTURE_ACK` (the same test cluster name), and
`MCP_HYDROLIX_E2E_FIXTURE_ORG` (the intended organization UUID).
Set `MCP_HYDROLIX_E2E_FIXTURE_CUSTOMER` only if that organization requires an
explicit customer UUID. Operator overrides are rejected before deployment.

```bash
MCP_HYDROLIX_E2E_ENV_FILE=/path/to/.env.e2e \
MCP_HYDROLIX_E2E_FIXTURE_SMOKE=1 \
  uv run pytest -q -m end_to_end tests/e2e/test_fixture_queries.py
```

This reuses the existing image deployment, advisory lock, authentication and
restore fixtures. To reuse a deployed image, set `MCP_HYDROLIX_E2E_SKIP_BUILD=1`
and pin its verified `MCP_HYDROLIX_E2E_IMAGE` and `MCP_HYDROLIX_E2E_IMAGE_TAG` in
the env file. Without the explicit shell opt-in, this test skips even in a
normal E2E run. Offline checks run with
`uv run pytest -q tests/test_e2e_fixture.py`.

## Alternative: image already published via publish-feature.yml

```bash
gh workflow run publish-feature.yml --ref il/test/end-to-end-harness
gh run watch

MCP_HYDROLIX_E2E_IMAGE=us-docker.pkg.dev/hdx-art/t/mcp-hydrolix \
MCP_HYDROLIX_E2E_SKIP_BUILD=1 \
  uv run pytest -m end_to_end tests/e2e/
```

The fixture detects ttl.sh by prefix and switches conventions automatically:

| Registry           | Tag convention                                |
| ------------------ | --------------------------------------------- |
| `ttl.sh/...`       | identity in image name; tag is `10m`          |
| anything else      | identity in tag; mirrors `publish-feature.yml` |

You can pin both `MCP_HYDROLIX_E2E_IMAGE` and `MCP_HYDROLIX_E2E_IMAGE_TAG`
explicitly to bypass derivation.

## Operator-version override (advanced)

By default the suite overrides only the **mcp-hydrolix container image** (via
the CR's `spec.containers`) and relies on whatever operator is already
reconciling the cluster. To exercise operator changes that aren't deployed yet
— e.g. new `mcp_hydrolix` tunables — you can pin the operator itself to a
specific image for the run.

This mutates shared cluster state, and not every operator upgrade is safe to
apply automatically, so it is **gated so it can't be triggered by accident**.
It engages only when all three are set:

1. `MCP_HYDROLIX_E2E_OPERATOR_IMAGE` — the full operator image ref to deploy.
   Unset (the default) means the operator is never touched.
2. `MCP_HYDROLIX_E2E_OPERATOR_DEPLOYMENT` — the operator Deployment name.
3. `MCP_HYDROLIX_E2E_OPERATOR_OVERRIDE_ACK` — must equal the resolved cluster
   name.

If `OPERATOR_IMAGE` is set without `OPERATOR_DEPLOYMENT` or a matching
`OPERATOR_OVERRIDE_ACK`, the run hard-fails instead of silently proceeding. A
bare `OPERATOR_IMAGE=...` can never engage the override, and the cluster-specific
ACK stops a copy-pasted env file from mutating the wrong cluster.

```bash
MCP_HYDROLIX_E2E_OPERATOR_IMAGE=us-docker.pkg.dev/hdx-art/t/operator:branch-my-feature-abc1234 \
MCP_HYDROLIX_E2E_OPERATOR_DEPLOYMENT=operator \
MCP_HYDROLIX_E2E_OPERATOR_OVERRIDE_ACK=hdx \
  uv run pytest -m end_to_end tests/e2e/
```

Optional knobs: `MCP_HYDROLIX_E2E_OPERATOR_NAMESPACE` (defaults to the CR
namespace) and `MCP_HYDROLIX_E2E_OPERATOR_CONTAINER` (defaults to the
Deployment name).

When engaged, the suite snapshots the operator Deployment's current image,
patches it to the override, waits for the operator to roll out (before the
mcp-hydrolix CR patch, so the new operator is the one that reconciles it), runs
the tests, then restores the original operator image on teardown. If the
restore fails, the failure message prints the exact `kubectl set image` command
to recover by hand.

## Cleanup behavior

Cleanup is wrapped in `try/finally` and runs even on `SIGINT` or test crash.
The original CR state is captured to disk **before** any patch is applied; if
the in-memory restore path fails, the disk snapshot remains as a manual
recovery aid.

If a previous run crashed before cleanup, the next run may detect the leftover
override and re-apply the snapshot before starting (idempotent recovery). This
detection only fires when the leftover image string contains
`mcp-hydrolix-e2e-` — the prefix used for ttl.sh-derived images. Runs that
override `MCP_HYDROLIX_E2E_IMAGE` to a non-ttl.sh registry leave images that
do not match this heuristic, so leftover state from those runs must be
cleaned up via the manual recovery CLI (see below). The advisory lock is
checked at startup regardless of the registry path, so a stale lock will
always be surfaced.

## Manual recovery

If for some reason the suite leaves the cluster in a patched state and
auto-recovery does not run (e.g. you killed the process while it was holding
the lock), use the standalone CLI:

```bash
uv run python -m tests.e2e._kube cleanup
```

This reads the most recent snapshot from `~/.cache/mcp-hydrolix-e2e/`, restores
the CR, and removes the advisory lock annotation. Flags:

- `--snapshot <path>` — point at an explicit snapshot file instead of the most
  recent under the cache dir.
- `--kubeconfig <path>` — use a specific kubeconfig file (defaults to
  `KUBECONFIG`/`$HOME/.kube/config`).
- `--kube-context <name>` — use a specific kubectl context (defaults to the
  active one). The CLI prints the resolved context to stderr before patching
  so you can abort if the wrong cluster is selected.

## Troubleshooting

- **All e2e tests show SKIPPED:** no `.env.e2e` file exists. Copy
  `.env.e2e.example` to `.env.e2e` and fill in `HYDROLIX_USER`,
  `HYDROLIX_PASSWORD`, and `MCP_HYDROLIX_E2E_KUBE_CONTEXT`.
- **`advisory lock held by another run`:** another machine or session is mid-run
  against the same cluster. Verify there is no other invocation, then remove
  the `mcp-hydrolix-e2e/lock` annotation from the CR by hand:
  `kubectl annotate hydrolixclusters/<name> mcp-hydrolix-e2e/lock-`.
- **Rollout timeout:** the failure message includes the last observed pod
  statuses and `unavailable_replicas`. Common causes: the new image fails
  its readiness or liveness probe (e.g. missing `/healthz` endpoint), or
  the scheduler is slow. Check pod events with
  `kubectl describe pod -l app=mcp-hydrolix` for probe failures or
  CrashLoopBackOff. Bump `MCP_HYDROLIX_E2E_READY_TIMEOUT` only after
  ruling out probe issues.
- **`Expected all 'mcp-hydrolix' pods to run <image>`:** the rollout
  completed per Deployment status, but at least one pod is still running a
  different image. This typically means a parallel branch changed the
  readiness/liveness probe contract and the image under test does not
  satisfy the probe the cluster expects. Merge the probe changes into your
  branch and rebuild.
- **`mcp_hydrolix.enabled` is false:** the suite refuses to flip it. Enable
  MCP via `spec.mcp_hydrolix.enabled` on the CR or run against a different
  cluster.

## Enabling in CI

Once `HYDROLIX_USER`, `HYDROLIX_PASSWORD`, and `MCP_HYDROLIX_E2E_KUBE_CONTEXT`
(and a kubeconfig + image registry credentials) are wired into repository secrets, change the CI step in
`.github/workflows/tests.yaml` from `uv run pytest -m "not end_to_end"` back
to `uv run pytest`.
