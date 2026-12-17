"""HTTP request logging with service-account attribution (HDX-11151).

Emits one structured INFO log line per HTTP MCP request, with service-account
attribution when available. Also logs service-account requests over stdio.

The service-account attribution is a temporary stopgap. The fuller picture
lives on query-head, which will eventually log service-account queries directly;
once that ships, the SA attribution can be retired while retaining HTTP telemetry.
See HDX-11151.

NOTE: the ticket also asks for the *creator's* email per request. Today neither
the JWT (``iss``, ``aud``, ``sub``, ``iat``, ``exp``, ``jti``) nor the
``ServiceAccount`` record in turbine carries that field, so it can't be logged
from the MCP side. It would land here too if turbine grows a ``created_by``
field and bakes it into the JWT claim set.

This middleware predates the OpenSpec workflow now in the repo (introduced
in #102, refined in #104 and #106). Its design lives in the PR description
rather than as an OpenSpec proposal/spec. Future features should use that
workflow.
"""

from __future__ import annotations

import logging
from typing import Any

from fastmcp.server.dependencies import get_http_request
from fastmcp.server.middleware import Middleware, MiddlewareContext

from mcp_hydrolix.auth import ServiceAccountToken, get_request_credential
from mcp_hydrolix.mcp_env import get_config


# Keep the original logger name for downstream log filters.
logger = logging.getLogger("mcp_hydrolix.sa_attribution")


def _http_request_fields(context: MiddlewareContext) -> dict[str, Any]:
    # Available during initialize as well as subsequent HTTP requests.
    try:
        request = get_http_request()
    except RuntimeError:
        return {}
    if request is None:
        return {}

    # JsonFormatter handles escaping; preserve the received value.
    user_agent = request.headers.get("user-agent")
    return {"mcp_method": context.method} | (
        {"user_agent": user_agent} if user_agent is not None else {}
    )


def _service_account_fields() -> dict[str, Any]:
    # Resolve the effective credential (per-request bearer first, env
    # default fallback). HTTP telemetry does not require SA attribution.
    try:
        credential = get_config().creds_with(get_request_credential())
    except ValueError:
        return {}
    # Only the SA subtype carries service_account_id.
    return (
        {"service_account_id": credential.service_account_id}
        if isinstance(credential, ServiceAccountToken)
        else {}
    )


def _tool_fields(context: MiddlewareContext) -> dict[str, Any]:
    tool_name = getattr(context.message, "name", None) if context.method == "tools/call" else None
    return {"tool_name": tool_name} if tool_name is not None else {}


class ServiceAccountAttributionMiddleware(Middleware):
    """Log one structured line per HTTP MCP request or service-account request.

    The log line carries ``service_account_id`` (and ``tool_name`` for
    ``tools/call``) as top-level JSON fields via the ``JsonFormatter``
    extra-surfacing pass, so log processors can index/filter on them directly.
    HTTP requests also carry ``mcp_method`` and the verbatim ``user_agent``
    when present, even without a service-account credential.

    Resolves the effective credential the same way ``create_hydrolix_client``
    does: a per-request bearer token (HTTP transport) takes precedence; if
    absent, falls back to the env-configured default credential (the typical
    stdio case under Claude Code, where ``HYDROLIX_TOKEN`` is set at server
    launch and there is no per-request auth context).
    """

    async def on_request(self, context: MiddlewareContext, call_next) -> Any:
        # Best-effort logging must not turn a logging-path failure into a request error.
        try:
            fields = _http_request_fields(context) | _service_account_fields()
            # A tool name alone must not enable logging for non-SA stdio requests.
            if fields:
                logger.info("mcp_request", extra=fields | _tool_fields(context))
        except Exception:
            logger.debug("MCP request logging failed", exc_info=True)

        return await call_next(context)
