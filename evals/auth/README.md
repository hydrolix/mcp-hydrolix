# Claude federation smoke check

The [workflow](../../.github/workflows/eval-auth-smoke.yml) exchanges a GitHub
OIDC assertion and requests `GET /v1/models?limit=1`. It makes no inference calls
and logs only fixed status messages and HTTP status codes.

Live authentication permits manual dispatch only on `main` or the same-repository
branch `emanb29/claude-federation-smoke`, using the `claude` environment. GitHub
may create a deployment record for this job. Set Actions variables `ANTHROPIC_FEDERATION_RULE_ID` and
`ANTHROPIC_ORGANIZATION_ID`; optionally set `ANTHROPIC_SERVICE_ACCOUNT_ID` and
`ANTHROPIC_WORKSPACE_ID` (required for rules covering multiple workspaces).
The [federation rule](https://platform.claude.com/docs/en/manage-claude/wif-providers/github-actions)
uses audience `https://api.anthropic.com` and this repository's exact immutable
OIDC subject in environment `claude`. The ref, event, and workflow checks are
local workflow/script restrictions, not federation-rule claim restrictions.
The script derives repository and owner IDs from the job and validates identifiers
before requesting OIDC.

Dispatch the smoke branch (or use `--ref main`):

```sh
gh workflow run eval-auth-smoke.yml --repo hydrolix/mcp-hydrolix --ref emanb29/claude-federation-smoke
```

Success reports `exchange: succeeded` and `models: authorized`. Tokens stay in
memory; failures stop without retries. No stored credentials are used.

Pull requests run only synthetic tests, with read-only permissions and no
environment or OIDC access. Run the same dependency-free tests locally with Bun:

```sh
bun --no-env-file test ./evals/auth/smoke.test.mjs
```

With federation IDs exported, `bun --no-env-file evals/auth/smoke.mjs --check-config`
validates configuration without authenticating or making requests.
