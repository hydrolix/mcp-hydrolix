# Configuration Reference

Endpoint overrides, deprecated aliases, and optional tuning variables for the Hydrolix connection. For required connection and authentication variables (`HYDROLIX_URL`, `HYDROLIX_TOKEN`, `HYDROLIX_USER`/`HYDROLIX_PASSWORD`) and per-request authentication with HTTP transport, see [Environment Variables](../README.md#environment-variables) in the main README.

Set these variables in the MCP config block (see [Configuration Example (Claude Desktop)](../README.md#configuration-example-claude-desktop) in the main README), a `.env` file, or the environment directly.

## Endpoint overrides

These override the values derived from `HYDROLIX_URL`. They are useful for in-cluster deployments where the HTTP query endpoint and the version-API live at different internal hostnames or ports. Override precedence: explicit new var > deprecated alias > `HYDROLIX_URL`-derived > hard default.

* `HYDROLIX_HTTP_QUERY_HOST` / `HYDROLIX_HTTP_QUERY_PORT` / `HYDROLIX_HTTP_QUERY_SECURE`: override the ClickHouse HTTP query endpoint.
* `HYDROLIX_HTTP_QUERY_PATH`: override the request path for the ClickHouse HTTP query endpoint (default `/query`, matching Traefik's external routing; set to `/` for in-cluster targets that serve queries at the root).
* `HYDROLIX_VERSION_API_HOST` / `HYDROLIX_VERSION_API_PORT` / `HYDROLIX_VERSION_API_SECURE`: override the REST `/version` probe endpoint. `HYDROLIX_VERSION_API_SECURE` inherits from the resolved HTTP-query secure value by default.

## Deprecated variables

The following are still honored during the transition window but will be removed in a future release. Migrate at your convenience:

| Deprecated | Replacement |
|---|---|
| `HYDROLIX_HOST` | `HYDROLIX_URL` (preferred) or `HYDROLIX_HTTP_QUERY_HOST` |
| `HYDROLIX_PORT` | `HYDROLIX_HTTP_QUERY_PORT` |
| `HYDROLIX_SECURE` | `HYDROLIX_HTTP_QUERY_SECURE` |
| `HYDROLIX_API_HOST` | `HYDROLIX_VERSION_API_HOST` |
| `HYDROLIX_API_PORT` | `HYDROLIX_VERSION_API_PORT` |
| `HYDROLIX_PROXY_PATH` | `HYDROLIX_HTTP_QUERY_PATH` |

External operators using any of these will see a one-time startup warning advising the migration to `HYDROLIX_URL`. In-cluster (o6r-managed) deployments will not see this warning; their migration is handled by the platform.

## Optional Variables
* `HYDROLIX_VERIFY`: Enable/disable SSL certificate verification
  * Default: `"true"`
  * Set to `"false"` to disable certificate verification (not recommended for production)
* `HYDROLIX_CONNECT_TIMEOUT`: Connection timeout in seconds
  * Default: `30`
* `HYDROLIX_SEND_RECEIVE_TIMEOUT`: Send/receive timeout in seconds
  * Default: `300`
* `HYDROLIX_QUERY_TIMEOUT_SECS`: Per-query execution timeout in seconds
  * Default: `120`
* `HYDROLIX_QUERIES_POOL_SIZE`: Size of the client-side query executor thread pool (`executor_threads` passed to clickhouse-connect)
  * Default: `100`
  * Unrelated to `HYDROLIX_QUERY_POOL` / `HYDROLIX_QUERY_HEAD_POOL`, which route queries to cluster-side pools
* `HYDROLIX_MCP_SERVER_TRANSPORT`: Sets the transport method for the MCP server.
  * Default: `"stdio"`
  * Valid options: `"stdio"`, `"http"`, `"sse"`. This is useful for local development with tools like MCP Inspector.
* `HYDROLIX_MCP_BIND_HOST`: Host to bind the MCP server to when using HTTP or SSE transport
  * Default: `"127.0.0.1"`
  * Set to `"0.0.0.0"` to bind to all network interfaces (useful for Docker or remote access)
  * Only used when transport is `"http"` or `"sse"`
* `HYDROLIX_MCP_BIND_PORT`: Port to bind the MCP server to when using HTTP or SSE transport
  * Default: `"8000"`
  * Only used when transport is `"http"` or `"sse"`

### Query SETTINGS overrides

These map to per-query Hydrolix/ClickHouse settings sent with every query:

* `HYDROLIX_QUERY_TIMERANGE_REQUIRED`: Whether SELECT queries must constrain their primary timestamp range (`hdx_query_timerange_required`)
  * Default: `"true"`
  * Only an explicit `"false"` disables the guard; any other value (including a typo) keeps it on
* `HYDROLIX_QUERY_MAX_MEMORY_USAGE`: Max bytes of memory a single query may use (`hdx_query_max_memory_usage`)
  * Default: `6442450944` (6 GiB)
* `HYDROLIX_QUERY_MAX_ATTEMPTS`: Max number of times Hydrolix retries a query (`hdx_query_max_attempts`)
  * Default: `1` (no retries)
* `HYDROLIX_QUERY_MAX_RESULT_ROWS`: Max number of rows a query may return (`hdx_query_max_result_rows`)
  * Default: `100000`
* `HYDROLIX_QUERY_MAX_RESULT_BYTES`: Max bytes a query may hold on the query head before it is cancelled (`hdx_query_max_result_bytes`)
  * Default: `67108864` (64 MiB); the Config API floor is `10000`

### Result truncation

* `HYDROLIX_MAX_RESULT_CELLS`: Default cell budget (rows × columns) for query result truncation
  * Default: `50000`
* `HYDROLIX_MAX_RESULT_CELLS_LIMIT`: Hard upper bound on the `max_cells` value callers may request; when set, a per-call value above it, or `max_cells=0`, is capped to it, so a caller can only lower the budget
  * Default: `0` (no cap); the cluster-managed deployment sets `200000`
  * Set a positive integer on shared HTTP/SSE deployments where one caller must not be able to switch truncation off
* `HYDROLIX_MAX_RAW_TIMERANGE`: Maximum time range in seconds allowed for queries against non-summary tables
  * Default: `86400` (24 hours)
  * Queries targeting summary tables are not affected by this limit
* `HYDROLIX_QUERY_POOL`: Name of the Hydrolix query pool to route queries to (sets `hdx_query_pool_name`)
  * Default: None (uses the cluster's default query pool)
  * When set, every query the server issues is routed to the named pool; the pool must already exist on the cluster
  * In platform-managed (in-cluster) deployments the cluster tunable is mapped onto this same variable; the deployment owns the environment, so its value is authoritative
* `HYDROLIX_QUERY_HEAD_POOL`: Name of the Hydrolix query-head pool to route this connection to
  * Default: None (uses the cluster's default query head)
  * The pool must be preconfigured on the cluster; if the named pool isn't configured, the connection falls back to the cluster's default query head pool
  * Unlike `HYDROLIX_QUERY_POOL`, which selects the query *peer* pool per query, this selects the query-head pool for the whole connection
* `HYDROLIX_HTTPS_PROXY` / `HYDROLIX_HTTP_PROXY`: Outbound proxy for reaching the Hydrolix cluster
  * Default: None (connect directly)
  * Set one to route the connection through a corporate proxy; include the scheme, e.g. `http://proxy.corp:8080`. If both are set, `HYDROLIX_HTTPS_PROXY` wins
  * The standard `HTTP_PROXY`/`HTTPS_PROXY` environment variables are **not** used — the server needs these explicit `HYDROLIX_`-prefixed vars
  * This is the single egress proxy for all cluster traffic, including the internal `/version` capability probe; the proxy must permit that request, or the server silently falls back to non-parameterized queries
  * Note: this is unrelated to `HYDROLIX_QUERIES_POOL_SIZE`, which sizes the client-side query thread pool
* `HYDROLIX_METRICS_ENABLED`: Enable Prometheus metrics
  * Default: `"false"`
  * The `status` label on `mcp_hydrolix_tool_calls_total` and `mcp_hydrolix_queries_total` is `success`, `error` or `cancelled`. A call is `cancelled` when its request times out (`HYDROLIX_MCP_REQUEST_TIMEOUT`), the client disconnects or, on `stdio` and `sse`, the client cancels it, so an alert on failing calls should include it. The server only stops waiting; the query may keep running on the cluster until `HYDROLIX_QUERY_TIMEOUT_SECS`

### Query text handling

`run_select_query` removes comments, a trailing semicolon and a trailing `FORMAT <name>` clause from the statement before running it: the driver selects the wire format itself, and a second FORMAT clause fails the statement. The text is read with sqlglot's ClickHouse tokenizer, never parsed, so comments, string literals and quoted identifiers are handled the way ClickHouse handles them, `format(...)` calls and columns named `format` are untouched, and summary-table statements are unaffected.

### Query attribution

Every query the server runs carries attribution in two Hydrolix query settings; both land in `hydro.logs` and `hdx.active_queries`.

* `hdx_query_admin_comment` is `User: <distribution> version: <version> transport: <transport>`, the prefix every Hydrolix connector writes, followed by optional colon-separated fields in this order: `sub: <subject> agent: <client>/<version> session: <id> trace: <traceparent> model: <model>`. Values use `[A-Za-z0-9._/@-]`, 64 characters each; empty fields are omitted; the string is capped at 512 bytes by dropping fields from the end (`model` first, the join keys last) and never the three leading fields.
  * `sub` is the subject of the credential that authenticated the query: the bearer token's `sub` claim (a service account id, or, behind a gateway that exchanges tokens per user, that user's id) or the basic-auth username. It is trustworthy by consequence, since the same credential authenticates the query and a forged value produces no log row. `hydro.logs.user` is the authoritative record when the query head fills it; `sub` is the same identity as this server saw it, and the key the gateway's audit log and the cluster's external identities join on.
  * `agent`, `model` and `trace` are attested by whoever set them, a gateway in front of the server or any client that can set headers; sanitization bounds them, nothing verifies them.
  * `session` groups the queries of one agent run on `stdio`, where it is one id per server process, and on `sse`, where it is the id of the client's connection; the server generates it. It is absent on the stateless HTTP transport, where `trace` is the join key.
* `hdx_query_comment`: the required `purpose` argument of `run_select_query`, collapsed to single spaces and capped at 256 characters; a blank purpose sends nothing.

The agent fields are resolved once per MCP request, in precedence order: the request headers `X-Hdx-Agent` (`<client>/<version>`), `X-Hdx-Model` and `traceparent`; then the `io.hydrolix/agent` and `io.hydrolix/model` keys of the request's MCP `_meta` (bare `agent` and `model` are accepted as a fallback); then the client name and version the client reports to MCP. On the sessionless `2026-07-28` protocol the client can send these with every request, so they are available on every transport. On older protocol versions they come from the `initialize` handshake, which stdio and SSE keep and the stateless HTTP transport does not. They are observability, not authorization.

### MCP protocol versions

The server speaks the sessionless `2026-07-28` MCP protocol and the older handshake-based versions at the same time. Each client negotiates the newest version both sides support, so no setting is needed and existing clients keep working. Clients that negotiate over the `sse` transport get a handshake-based version. The server does not offer `subscriptions/listen`, because its tools never change while it runs.

An `sse` connection belongs to the token that opened it. A client that switches to a new token must reconnect; until it does, its requests are answered with 404 `Could not find session`.

### Query results

JSON has no way to write NaN or infinity, so `run_select_query` returns them as `null`, including inside arrays, tuples and maps. A client cannot tell them from SQL `NULL`; use `isNaN` or `isInfinite` in the query where the difference matters.

### Request logs

Each MCP request that uses a service account token, from the request or from `HYDROLIX_TOKEN`, writes one INFO `mcp_request` line carrying `service_account_id`, plus `tool_name` for tool calls. That includes `ping`, `server/discover`, unknown methods and requests with invalid parameters. A `tools/call` with malformed parameters is logged without `tool_name` and is not counted in the tool metrics.

A request that sends an expired, malformed or incomplete token, or one issued in the future, writes one WARNING `mcp_request_unusable_token` line instead, carrying `reason` and `mcp_method`, plus `tool_name` for tool calls. The token itself is never logged. `HYDROLIX_TOKEN` is checked only at startup. Such a client can still connect and list tools; the reason reaches it as the error of its first tool call.

Notifications, and requests the transport rejects before MCP handling such as invalid JSON, write neither line. Method and tool names are cut to 128 characters.

### Tool policy

Every tool the server registers is read-only. A future write tool must declare `destructiveHint=True`, require confirmation from the client before it runs, and be added to the allow-list in `tests/test_write_tool_policy.py`; the test suite enforces this.

### Per-request credentials

Only used when `HYDROLIX_MCP_SERVER_TRANSPORT` is `"http"` or `"sse"`:

* `HYDROLIX_ALLOW_TOKEN_QUERY_PARAM`: Accept a service-account token in the `?token=<token>` query parameter as well as in the `Authorization: Bearer` header
  * Default: `"true"`; the form exists for MCP clients that cannot send headers, and the access-log filter redacts the value
  * Set to `"false"` on deployments where every client sends the header, for example behind a gateway that authenticates callers itself; the server logs the choice at startup. Only an explicit `"false"` disables it

### HTTP/SSE worker tuning

Only used when `HYDROLIX_MCP_SERVER_TRANSPORT` is `"http"` or `"sse"`:

* `HYDROLIX_MCP_WORKERS`: Number of worker processes
  * Default: `1`
* `HYDROLIX_MCP_WORKER_CONNECTIONS`: Max number of concurrent requests per worker
  * Default: `100`
* `HYDROLIX_MCP_REQUEST_TIMEOUT`: Request timeout in seconds
  * Default: `120`
* `HYDROLIX_MCP_MAX_REQUESTS`: Max HTTP requests a worker serves before being gracefully recycled (uvicorn `limit_max_requests`, parallels gunicorn's `max_requests`)
  * Default: `10000`
  * Set to `0` to disable. Only effective with `HYDROLIX_MCP_WORKERS > 1` — single-worker mode has no supervisor to respawn the process
* `HYDROLIX_MCP_MAX_REQUESTS_JITTER`: Random jitter added to `HYDROLIX_MCP_MAX_REQUESTS` per worker, to prevent all workers recycling simultaneously (uvicorn `limit_max_requests_jitter`)
  * Default: `1000`
* `HYDROLIX_MCP_MAX_KEEPALIVE`: Seconds idle keepalive connections are kept alive
  * Default: `10`
* `HYDROLIX_MCP_GRACEFUL_TIMEOUT`: Seconds to wait for in-flight requests during shutdown
  * Default: same as `HYDROLIX_MCP_REQUEST_TIMEOUT`
* `HYDROLIX_MCP_WORKER_HEALTHCHECK_TIMEOUT`: Seconds the supervisor waits for a worker ping response before killing it (uvicorn `timeout_worker_healthcheck`)
  * Default: `15`

### Escape hatches

* `MCP_HYDROLIX_TRUSTSTORE_DISABLE`: Disable injecting the OS trust store into Python's SSL context (note the `MCP_HYDROLIX_` prefix, not `HYDROLIX_`)
  * Default: unset (truststore injection enabled)
  * Set to exactly `"1"` to disable; any other value (including unset) leaves injection enabled


For MCP Inspector or remote access with HTTP transport:

```env
HYDROLIX_URL=https://my-cluster.hydrolix.net
HYDROLIX_USER=default
HYDROLIX_PASSWORD=myPassword
HYDROLIX_MCP_SERVER_TRANSPORT=http
HYDROLIX_MCP_BIND_HOST=0.0.0.0  # Bind to all interfaces
HYDROLIX_MCP_BIND_PORT=4200  # Custom port (default: 8000)
```

When using HTTP transport, the server will run on the configured port (default 8000). For example, with the above configuration:
- MCP endpoint: `http://localhost:4200/mcp`
- Health check: `http://localhost:4200/health`

Note: The bind host and port settings are only used when transport is set to "http" or "sse".

For authentication (including per-request authentication with HTTP transport, and the recommendation to use a Bearer header), see [Environment Variables](../README.md#environment-variables) in the main README.
