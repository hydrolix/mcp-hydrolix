# Operating the server

What to expect from a running server: its logs, its metrics and how clients connect. For settings, see [CONFIG.md](CONFIG.md). For the health check endpoint, see the [README](../README.md#health-check-endpoint).

## Request logs

Each MCP request that uses a service account token, from the request or from `HYDROLIX_TOKEN`, writes one INFO `mcp_request` line carrying `service_account_id`, plus `tool_name` for tool calls. That includes `ping`, `server/discover`, unknown methods and requests with invalid parameters, so count the lines that have `tool_name` to measure tool calls. Tool names are cut to 128 characters, and a `tools/call` with malformed parameters is logged without `tool_name`.

Notifications, and requests the transport rejects before MCP handling such as invalid JSON, write no line.

## Rejected tokens

A request that sends an expired, malformed or incomplete token, or one issued in the future, is answered with HTTP 401. It writes one WARNING `mcp_request_unusable_token` line whose `reason` says what is wrong. The client only gets a general message, so look here first when a user cannot connect. The token itself is never logged.

This is an early check: the server cannot verify a token's signature, so the cluster still decides whether it is genuine. `HYDROLIX_TOKEN` is checked only at startup.

## Cancelled calls

The `status` label on the `mcp_hydrolix_tool_calls_total` and `mcp_hydrolix_queries_total` metrics is `success`, `error` or `cancelled`. A call is `cancelled` when its request times out (`HYDROLIX_MCP_REQUEST_TIMEOUT`), the client disconnects or, on `stdio` and `sse`, the client cancels it. An alert on failing calls should include it.

The server only stops waiting. The query may keep running on the cluster until `HYDROLIX_QUERY_TIMEOUT_SECS`.

## Client connections

The server speaks the sessionless `2026-07-28` MCP protocol and the older handshake-based versions at the same time. Each client negotiates the newest version both sides support, which over the `sse` transport is a handshake-based one.

An `sse` connection belongs to the token that opened it. A client that switches to a new token must reconnect; until it does, its requests are answered with 404 `Could not find session`.
