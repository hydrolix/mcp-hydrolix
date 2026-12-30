"""Unusable bearer tokens reach the client as a clear error (HDX-13317).

FastMCP 4 hides unexpected exceptions raised in middleware behind "Internal server
error", so ``get_request_credential`` must turn every token problem into the one
error type that the middleware handles.
"""

from __future__ import annotations

import jwt
import pytest

from mcp_hydrolix import auth
from mcp_hydrolix.auth import (
    HydrolixCredentialChain,
    UnusableTokenError,
    get_request_credential,
)

CLAIMS = {"sub": "synthetic", "iss": "test", "iat": 1, "exp": 9999999999}


def _encode(**changes) -> str:
    claims = {k: v for k, v in (CLAIMS | changes).items() if v is not None}
    return jwt.encode(claims, "k" * 32)


@pytest.fixture
def present(monkeypatch):
    async def _present(token: str) -> None:
        access = await HydrolixCredentialChain(None).verify_token(token)
        monkeypatch.setattr(auth, "get_access_token", lambda: access)

    return _present


async def test_valid_token_resolves(present):
    await present(_encode())
    assert get_request_credential().subject == "synthetic"


@pytest.mark.parametrize(
    ("token", "message"),
    [
        ("not-a-jwt", "invalid"),
        (_encode(exp=2), "expired"),
        (_encode(iat=9999999999), "not valid yet"),
        (_encode(exp=None), "no 'exp' claim"),
        (_encode(sub=None), "no 'sub' claim"),
    ],
    ids=["garbage", "expired", "issued-in-future", "no-exp", "no-sub"],
)
async def test_unusable_token_raises_with_the_reason(present, token, message):
    await present(token)
    with pytest.raises(UnusableTokenError, match=message):
        get_request_credential()
