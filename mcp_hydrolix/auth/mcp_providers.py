"""Authentication backends and providers for MCP Hydrolix server."""

import logging
import time
from abc import abstractmethod, ABC
from typing import List, ClassVar, Final, Optional

import jwt
from fastmcp.server.auth import AccessToken as FastMCPAccessToken, AuthProvider
from mcp.server.auth.middleware.auth_context import (
    AuthContextMiddleware as McpAuthContextMiddleware,
)
from mcp.server.auth.middleware.bearer_auth import (
    AuthenticatedUser as McpAuthenticatedUser,
    BearerAuthBackend,
)
from mcp.server.auth.provider import TokenVerifier as McpTokenVerifier
from starlette.authentication import AuthCredentials, AuthenticationBackend
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import HTTPConnection, Request

from mcp_hydrolix.auth.credentials import HydrolixCredential, ServiceAccountToken

logger = logging.getLogger(__name__)

TOKEN_PARAM: Final[str] = "token"


class ChainedAuthBackend(AuthenticationBackend):
    """
    Generic authentication backend that tries multiple backends in order. Returns the first successful
    authentication result. Only tries an auth method once all previous auth methods have failed.
    """

    def __init__(self, backends: List[AuthenticationBackend]):
        self.backends = backends

    async def authenticate(self, conn: HTTPConnection):
        # due to a very strange quirk of python syntax, this CANNOT be an anonymous async generator. The quirk is
        # that async generator expressions aren't allowed to have `await` in their if conditions (though async
        # generators have no such restriction on their if statements)
        async def successful_results():
            for backend in self.backends:
                if (result := await backend.authenticate(conn)) is not None:
                    yield result

        return await anext(successful_results(), None)


class GetParamAuthBackend(AuthenticationBackend):
    """
    Authentication backend that validates tokens from a query parameter
    """

    def __init__(self, token_verifier: McpTokenVerifier, token_get_param: str):
        self.token_verifier = token_verifier
        self.token_get_param = token_get_param

    async def authenticate(self, conn: HTTPConnection):
        token = Request(conn.scope).query_params.get(self.token_get_param)

        if token is None:
            return None

        # Validate the token with the verifier
        auth_info = await self.token_verifier.verify_token(token)

        if not auth_info:
            return None

        if auth_info.expires_at and auth_info.expires_at < int(time.time()):
            return None

        return AuthCredentials(auth_info.scopes), McpAuthenticatedUser(auth_info)


class AccessToken(FastMCPAccessToken, ABC):
    @abstractmethod
    def as_credential(self) -> HydrolixCredential:
        """The credential this token stands for.

        Raises ``ValueError`` with the reason if it cannot be used. The message never
        contains the token.
        """
        ...


class HydrolixCredentialChain(AuthProvider):
    """
    AuthProvider that authenticates with the following precedence (highest to lowest):

    1. Per-request Bearer token: Service account token via Authorization: Bearer <token> header
    2. Per-request GET parameter: Service account token via ?token=<token> query parameter,
       unless ``allow_token_query_param`` is False (HYDROLIX_ALLOW_TOKEN_QUERY_PARAM=false).
       It exists for MCP clients that cannot send headers; the access-log filter redacts the
       value, and deployments whose clients can all send the header turn it off.

    NB MCP-standard oAuth is not currently implemented
    NB all per-request credentials take precedence over all environment-variable-supplied credentials
    """

    class ServiceAccountAccess(AccessToken):
        FAKE_CLIENT_ID: ClassVar[Final[str]] = "MCP_CLIENT_VIA_SERVICE_ACCOUNT"
        FAKE_SCOPE: ClassVar[Final[str]] = "MCP_SERVICE_ACCOUNT_SCOPE"

        expected_issuer: Optional[str] = None

        def as_credential(self) -> ServiceAccountToken:
            try:
                return ServiceAccountToken(self.token, self.expected_issuer)
            except jwt.ExpiredSignatureError as err:
                raise ValueError("The provided access token has expired.") from err
            except jwt.ImmatureSignatureError as err:
                raise ValueError(
                    "The provided access token is not valid yet. Check that the clocks of "
                    "its issuer and this server agree."
                ) from err
            except KeyError as err:
                # A well-formed JWT that lacks a claim ServiceAccountToken requires.
                raise ValueError(
                    f"The provided access token is invalid: it has no {err} claim."
                ) from err
            except jwt.InvalidTokenError as err:
                raise ValueError("The provided access token is invalid.") from err

    def __init__(self, expected_issuer: Optional[str], *, allow_token_query_param: bool = True):
        """
        Initialize HydrolixCredentialChain.

        Args:
            expected_issuer: The issuer URL that must be used (mitigates credential-stuffing)
            allow_token_query_param: Also accept the token from the ``?token=`` query parameter
        """
        super().__init__()
        self.expected_issuer = expected_issuer
        self.allow_token_query_param = allow_token_query_param

    async def verify_token(self, token: str) -> AccessToken | None:
        """
        Turn away a `token` that cannot be used, so that the client gets a 401 and can
        renew it. This is an early check, not proof: the signature cannot be verified here,
        and the cluster decides whether a token is genuine.
        See ChainedAuthBackend for how the token is obtained in the first place.
        Authorization is performed by individual endpoints via `fastmcp.server.dependencies.get_access_token`
        """
        access = HydrolixCredentialChain.ServiceAccountAccess(
            token=token,
            client_id=HydrolixCredentialChain.ServiceAccountAccess.FAKE_CLIENT_ID,
            scopes=[HydrolixCredentialChain.ServiceAccountAccess.FAKE_SCOPE],
            expires_at=None,
            resource=None,
            claims={},
            expected_issuer=self.expected_issuer,
        )
        try:
            access.as_credential()
        except ValueError as err:
            # The client only gets a general message, so the reason has to be logged.
            logger.warning("mcp_request_unusable_token", extra={"reason": str(err)})
            return None
        return access

    def sent_token(self, conn: HTTPConnection) -> bool:
        """Whether the request carries a token at all, usable or not.

        Routes that work without a token need this: to them, a token that
        ``verify_token`` turned away looks the same as none.
        """
        if conn.headers.get("Authorization", "").lower().startswith("bearer "):
            return True
        return self.allow_token_query_param and TOKEN_PARAM in conn.query_params

    def backends(self) -> List[AuthenticationBackend]:
        """The per-request credential sources, in precedence order."""
        chain: List[AuthenticationBackend] = [BearerAuthBackend(self)]
        if self.allow_token_query_param:
            chain.append(GetParamAuthBackend(self, TOKEN_PARAM))
        return chain

    def get_middleware(self) -> list:
        return [
            Middleware(AuthenticationMiddleware, backend=ChainedAuthBackend(self.backends())),
            Middleware(McpAuthContextMiddleware),
        ]
