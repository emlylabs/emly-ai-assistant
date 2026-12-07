"""How stored credentials become request headers (Strategy).

Adapters depend on ``AuthStrategy``, never on how a credential is stored
or refreshed, so the same adapter code serves an API key or an OAuth token.
"""
from __future__ import annotations

import base64
from abc import ABC, abstractmethod


class AuthStrategy(ABC):
    @abstractmethod
    async def headers(self) -> dict:
        """Headers that authenticate one request."""

    async def retry_after_unauthorized(self) -> bool:
        """The helpdesk answered 401. Return True when a retry may now succeed."""
        return False


class BasicTokenAuth(AuthStrategy):
    """HTTP Basic with a long-lived API token.

    Zendesk: ``{agent email}/token`` and the API token.
    Freshdesk: the API key and the literal ``X``.
    A 401 means the token is wrong or revoked; retrying cannot help.
    """

    def __init__(self, username: str, password: str):
        raw = f"{username}:{password}".encode("utf-8")
        self._header = "Basic " + base64.b64encode(raw).decode("ascii")

    async def headers(self) -> dict:
        return {"Authorization": self._header}

    def __repr__(self) -> str:  # never print the credential
        return "BasicTokenAuth(***)"


class ZohoOAuthAuth(AuthStrategy):
    """``Zoho-oauthtoken`` from a ``RefreshingTokenProxy``, refreshed once on a 401."""

    def __init__(self, tokens):
        self._tokens = tokens
        self._last = ""

    async def headers(self) -> dict:
        self._last = await self._tokens.access_token()
        return {"Authorization": f"Zoho-oauthtoken {self._last}"}

    async def retry_after_unauthorized(self) -> bool:
        refresh = getattr(self._tokens, "refresh_rejected", None)
        if refresh is None:
            return False
        await refresh(self._last)
        return True
