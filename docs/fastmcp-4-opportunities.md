# FastMCP 4 features to consider

The move to FastMCP 4 (HDX-13317) deliberately adopted no new features. This page records the FastMCP 4 features that look useful for this
server so that they can be picked up as separate work. It was written against FastMCP
4.2.12; check the [FastMCP docs](https://gofastmcp.com) before starting on any of them.

Several depend on the client using the `2026-07-28` MCP protocol. Older clients keep
working but do not get the feature.

| Feature | Use here | Main cost or risk |
| --- | --- | --- |
| Cache hints | Fewer repeated `tools/list` calls | Clients may see a stale tool list after a deploy |
| Gateway routing headers | Route, limit or audit by tool at the gateway | Work is mostly in the gateway |
| Server-hosted skills | Ship query guidance with the server | Few clients support it yet |
| OpenTelemetry spans | Trace a request from client to query | Needs an SDK, an exporter and aligned trace ids |
| Background tasks | Queries that outlast the request timeout | Needs Redis or Valkey for several workers |
| Interactive tools | Confirm a write before it runs | Only relevant once a write tool exists |
| Auth changes | Inputs to the OAuth work | Design must be checked against v4 |

## Good first candidates

### Cache hints

`FastMCP(cache_ttl=..., cache_scope=...)` tells clients how long they may reuse list
responses. Our tool list only changes on a deploy, so a short lifetime would remove
repeated `tools/list` traffic. Tool results are not affected. The hint only helps with
clients that use the new protocol and choose to cache.

### Gateway routing headers

On the new protocol, HTTP requests name the method and tool in the `Mcp-Method` and
`Mcp-Name` headers. A gateway in front of the server can apply per-tool routing, rate
limits or audit rules without parsing the request body. The server checks the headers
against the body only when `MCP-Protocol-Version` is `2026-07-28`. For any other request a
limit or audit rule must ignore them and inspect the body, or refuse the request.

### Server-hosted skills

`SkillCatalogProvider` (4.2) serves skill files next to the tools. Guidance on writing
good Hydrolix queries, such as always filtering on the time column and using summary
tables correctly, could live here and update with each deploy. Any client can read the
files as resources, but automatic discovery relies on the MCP Skills extension, which few
clients support so far.

## Larger pieces of work

### OpenTelemetry spans

FastMCP is already instrumented, and was before version 4, but its spans do nothing until
an OpenTelemetry SDK and exporter are configured. FastMCP takes the parent trace from the
request's `_meta`, while the `trace` field in `hdx_query_admin_comment` comes from the
`traceparent` header, so the two need aligning before they can be joined.

### Background tasks

The optional `fastmcp-tasks` package lets a supporting client start a tool, poll it and
collect the result later. This suits queries that run longer than the HTTP request
timeout. Several points need a design first:

* The default in-memory backend works in a single process only. Deployments with several
  workers or replicas need Redis or Valkey.
* Task state includes the caller's access token and headers, so encryption at rest
  (`FASTMCP_TASKS_ENCRYPTION_KEY`) has to be part of the design.
* Per-request credentials, query attribution and query timeouts must be shown to work in
  the background worker.

### Interactive tools

A tool can now return a request for input and be called again with the answer, with no
state held on the server in between. This fits our stateless HTTP transport and the rule
in [CONFIG.md](CONFIG.md#tool-policy) that a future write tool must get confirmation
before it runs. With several workers or replicas, they need a shared key to accept each
other's requests for input. Clients on older protocols need a different mechanism or a refusal.

### Auth changes

FastMCP 4 adds role checks and errors that name the missing scopes. Review these before
implementing the pending OAuth changes under `openspec/changes/oauth-*`. The
`oauth-jwt-verifier` design records behaviour it verified on FastMCP 3.3.0. Its note that
no clock leeway is applied to `exp` still holds on 4.2.12, but tokens are now also rejected
before their `nbf` time, with 30 seconds of tolerance.
