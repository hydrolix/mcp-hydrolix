"""Resolve the request half of the attribution once per MCP request (HDX-12008).

This is the transport adapter for ``mcp_hydrolix.attribution``. It reads the
HTTP headers, the request's MCP ``_meta``, the client info the client reports
and the session id inside the middleware, the one place where "this is
the request's ``_meta``" is unambiguous, and stores the result in a context
variable that ``execute_query`` reads for every query the request issues. One
tool call can issue several queries (a DESCRIBE per referenced table plus the
statement), so this runs once per request, not once per query.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Any, Final, Optional
from uuid import uuid4

from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import Middleware, MiddlewareContext

from mcp_hydrolix.attribution import RequestAttribution, resolve_request_attribution

logger = logging.getLogger(__name__)

# A stdio server process serves exactly one client, so one id per process names one
# agent run. FastMCP's own session id cannot: on the sessionless 2026-07-28
# protocol it changes on every request.
STDIO_SESSION_ID: Final[str] = str(uuid4())

_CURRENT: ContextVar[RequestAttribution] = ContextVar(
    "mcp_hydrolix_request_attribution", default=RequestAttribution()
)


def current_attribution() -> RequestAttribution:
    """The attribution resolved for the current MCP request; empty outside one."""
    return _CURRENT.get()


def _client_info(ctx: Any) -> Optional[str]:
    """``<name>/<version>`` from the client info the SDK session holds, when it has any.

    It comes from the ``initialize`` handshake on connections that keep one, and from
    each request's own ``_meta`` on the sessionless 2026-07-28 protocol.
    """
    info = getattr(getattr(ctx.session, "client_params", None), "client_info", None)
    name = getattr(info, "name", None)
    if not name:
        return None
    version = getattr(info, "version", None)
    return f"{name}/{version}" if version else str(name)


def _meta_extra(meta: Any) -> dict[str, Any]:
    """The keys of a request ``_meta`` object, which MCP SDK 2 passes as a plain dict."""
    return dict(meta or {})


def _request_meta(context: MiddlewareContext, ctx: Any) -> dict[str, Any]:
    """The request's ``_meta`` application keys.

    FastMCP rebuilds the request message before middleware runs and drops the
    client's ``_meta``; the SDK's request context keeps the original, so it is
    read first. ``message.meta`` is the fallback for a message that still carries it.
    """
    if ctx is not None:
        try:
            found = _meta_extra(getattr(ctx.request_context, "meta", None))
            if found:
                return found
        except Exception:
            logger.debug("attribution: request _meta unavailable", exc_info=True)
    return _meta_extra(getattr(getattr(context, "message", None), "meta", None))


def _session_id(ctx: Any) -> Optional[str]:
    """The id grouping one agent run, on the transports where a connection is one run.

    On stateless streamable HTTP FastMCP would mint a fresh UUID per request (pure
    log cardinality) unless the client sends Mcp-Session-Id, so the field is
    omitted there and trace is the join key instead.
    """
    if ctx.transport == "stdio":
        return STDIO_SESSION_ID
    if ctx.transport == "sse":
        return ctx.session_id
    return None


def attribution_for(context: MiddlewareContext) -> RequestAttribution:
    """Extract the request inputs from FastMCP and resolve them; never raises."""
    # Lowercased, empty outside an HTTP request, and it never raises.
    headers = get_http_headers()
    client_info = session_id = None
    ctx = getattr(context, "fastmcp_context", None)
    meta_extra = _request_meta(context, ctx)
    if ctx is not None:
        try:
            client_info = _client_info(ctx)
            session_id = _session_id(ctx)
        except Exception:
            logger.debug("attribution: session fields unavailable", exc_info=True)
    return resolve_request_attribution(headers, meta_extra, client_info, session_id)


class RequestAttributionMiddleware(Middleware):
    """Resolve the request's attribution once and expose it to the queries it runs."""

    async def on_request(self, context: MiddlewareContext, call_next):
        token = _CURRENT.set(attribution_for(context))
        try:
            return await call_next(context)
        finally:
            _CURRENT.reset(token)
