"""Unusable bearer tokens are turned away, and the reason is logged (HDX-13317).

``tests/test_real_server.py`` checks what the client sees.
"""

from __future__ import annotations

import logging

import jwt
import pytest

from mcp_hydrolix import auth
from mcp_hydrolix.auth import HydrolixCredentialChain, get_request_credential

CLAIMS = {"sub": "synthetic", "iss": "test", "iat": 1, "exp": 9999999999}


def _encode(**changes) -> str:
    claims = {k: v for k, v in (CLAIMS | changes).items() if v is not None}
    return jwt.encode(claims, "k" * 32)


UNUSABLE = {
    "garbage": ("not-a-jwt", "is invalid"),
    "expired": (_encode(exp=2), "has expired"),
    "issued-in-future": (_encode(iat=9999999999), "not valid yet"),
    "no-exp": (_encode(exp=None), "no 'exp' claim"),
    "no-sub": (_encode(sub=None), "no 'sub' claim"),
}


async def test_valid_token_is_accepted(monkeypatch):
    access = await HydrolixCredentialChain(None).verify_token(_encode())
    monkeypatch.setattr(auth, "get_access_token", lambda: access)
    assert get_request_credential().subject == "synthetic"


@pytest.mark.parametrize(("token", "reason"), UNUSABLE.values(), ids=UNUSABLE)
async def test_unusable_token_is_rejected_and_logged(caplog, token, reason):
    with caplog.at_level(logging.WARNING, logger="mcp_hydrolix.auth.mcp_providers"):
        assert await HydrolixCredentialChain(None).verify_token(token) is None
    (record,) = caplog.records
    assert record.getMessage() == "mcp_request_unusable_token"
    assert reason in record.reason
    assert token not in str(record.__dict__)


async def test_token_that_expires_after_it_was_accepted(monkeypatch):
    access = await HydrolixCredentialChain(None).verify_token(_encode())
    access.token = _encode(exp=2)
    monkeypatch.setattr(auth, "get_access_token", lambda: access)
    with pytest.raises(ValueError, match="has expired"):
        get_request_credential()
