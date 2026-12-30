"""Per-request service-account attribution logging (HDX-11151).

Emits one structured INFO log line per authenticated MCP request so log
aggregators can tie queries back to a specific service account, or one WARNING
when the request's token is unusable.

This is a temporary stopgap. The fuller picture lives on query-head, which
will eventually log service-account queries directly; once that ships, this
middleware can be retired. See HDX-11151.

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
from typing import Any, Final

from fastmcp.server.middleware import Middleware, MiddlewareContext

from mcp_hydrolix.auth import ServiceAccountToken, get_request_credential
from mcp_hydrolix.mcp_env import get_config


logger = logging.getLogger(__name__)

# The client chooses the method and tool names, and needs no valid token to be logged.
MAX_NAME_CHARS: Final[int] = 128


def _tool_fields(context: MiddlewareContext) -> dict[str, Any]:
    name = getattr(context.message, "name", None) if context.method == "tools/call" else None
    return {"tool_name": str(name)[:MAX_NAME_CHARS]} if name is not None else {}


class ServiceAccountAttributionMiddleware(Middleware):
    """Log one structured line per authenticated MCP request.

    The log line carries ``service_account_id`` (and ``tool_name`` for
    ``tools/call``) as top-level JSON fields via the ``JsonFormatter``
    extra-surfacing pass, so log processors can index/filter on them directly.

    Resolves the effective credential the same way ``create_hydrolix_client``
    does: a per-request bearer token (HTTP transport) takes precedence; if
    absent, falls back to the env-configured default credential (the typical
    stdio case under Claude Code, where ``HYDROLIX_TOKEN`` is set at server
    launch and there is no per-request auth context).

    A request whose token is unusable is logged as a warning with the reason and
    then continues, so that a tool call can report the reason to the client.
    """

    async def on_request(self, context: MiddlewareContext, call_next) -> Any:
        # Resolve the effective credential: per-request bearer first, env default
        # as the fallback. The two steps fail for different reasons.
        try:
            request_credential = get_request_credential()
        except ValueError as err:
            logger.warning(
                "mcp_request_unusable_token",
                extra={"mcp_method": str(context.method)[:MAX_NAME_CHARS], "reason": str(err)}
                | _tool_fields(context),
            )
            return await call_next(context)
        try:
            credential = get_config().creds_with(request_credential)
        except ValueError:
            # No credential is configured either, so there is nothing to attribute.
            return await call_next(context)

        # Best-effort logging. ``credential`` may be ``HydrolixCredential``
        # (abstract); only the SA subtype carries ``service_account_id``, so
        # non-SA credentials (e.g. UsernamePassword) skip cleanly via the
        # isinstance guard. The broad ``except`` is a safety net so an
        # unexpected logging-path failure can't turn into a request error.
        try:
            if isinstance(credential, ServiceAccountToken):
                fields = {"service_account_id": credential.service_account_id}
                logger.info("mcp_request", extra=fields | _tool_fields(context))
        except Exception:
            logger.debug("SA attribution logging failed", exc_info=True)

        return await call_next(context)
