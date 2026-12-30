"""Authentication package for MCP Hydrolix.

This package contains authentication-related types used to define hydrolix auth
in terms of FastMCP infrastructure
"""

from typing import Optional

from fastmcp.server.dependencies import get_access_token
from jwt import ExpiredSignatureError, ImmatureSignatureError, InvalidTokenError

from mcp_hydrolix.auth.credentials import (
    HydrolixCredential,
    ServiceAccountToken,
    UsernamePassword,
)
from mcp_hydrolix.auth.mcp_providers import (
    TOKEN_PARAM,
    AccessToken,
    ChainedAuthBackend,
    GetParamAuthBackend,
    HydrolixCredentialChain,
)


class UnusableTokenError(ValueError):
    """The request carries an access token that cannot be used.

    The message is safe to log and to show to the client; it never contains the token.
    """


def get_request_credential() -> Optional[HydrolixCredential]:
    """Resolve the per-request Hydrolix credential from the FastMCP auth context.

    Returns the credential decoded from the per-request access token (HTTP /
    SSE transports with a Bearer or ``?token=`` param), or ``None`` when there
    is no per-request auth context (stdio transport, or HTTP without a
    bearer). Callers typically pass the result to
    ``HydrolixConfig.creds_with(...)`` to fold in the env-supplied default.

    Raises ``UnusableTokenError`` if a token is present but cannot be used, and
    ``ValueError`` if it is of an unexpected access-token type. Middleware that calls
    this must catch both: FastMCP replaces unexpected exceptions from middleware with
    "Internal server error", which hides the reason from the client.
    """
    if (token := get_access_token()) is not None:
        if isinstance(token, AccessToken):
            try:
                return token.as_credential()
            except ExpiredSignatureError as err:
                raise UnusableTokenError("The provided access token has expired.") from err
            except ImmatureSignatureError as err:
                raise UnusableTokenError(
                    "The provided access token is not valid yet. Check that the clocks of "
                    "its issuer and this server agree."
                ) from err
            except KeyError as err:
                # A well-formed JWT that lacks a claim ServiceAccountToken requires.
                raise UnusableTokenError(
                    f"The provided access token is invalid: it has no {err} claim."
                ) from err
            except InvalidTokenError as err:
                raise UnusableTokenError("The provided access token is invalid.") from err
        else:
            raise ValueError(
                "Found non-hydrolix access token on request -- this should be impossible!"
            )
    return None


__all__ = [
    "HydrolixCredential",
    "ServiceAccountToken",
    "UsernamePassword",
    "AccessToken",
    "ChainedAuthBackend",
    "GetParamAuthBackend",
    "HydrolixCredentialChain",
    "TOKEN_PARAM",
    "UnusableTokenError",
    "get_request_credential",
]
