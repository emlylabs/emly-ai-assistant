"""OAuth pieces every authorization-code integration shares.

Vendor clients (Zoho, Salesforce) subclass ``FormOAuthClient`` and decide
hosts, scopes and parameters. Nothing here knows a vendor.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass
from typing import Optional

from integrations.common.errors import IntegrationAuthError
from integrations.common.http import error_code, make_client, read_json, send


@dataclass(frozen=True)
class TokenGrant:
    access_token: str
    refresh_token: Optional[str]
    expires_in: int
    api_domain: Optional[str] = None
    scopes: Optional[str] = None


def grant_scopes(payload: dict) -> Optional[str]:
    raw = payload.get("scopes", payload.get("scope"))
    if isinstance(raw, list):
        return " ".join(str(item) for item in raw if str(item).strip()) or None
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def grant_expires_in(
    payload: dict, default: Optional[int] = None, error_cls: type = IntegrationAuthError
) -> int:
    if default is not None and payload.get("expires_in") in (None, ""):
        return default
    try:
        value = int(payload.get("expires_in"))
    except (TypeError, ValueError):
        raise error_cls("no expires_in") from None
    if value <= 0:
        raise error_cls("no expires_in")
    return value


def parse_grant(
    payload: dict,
    *,
    require_refresh: bool,
    default_expires_in: Optional[int] = None,
    error_cls: type = IntegrationAuthError,
) -> TokenGrant:
    """``error_cls`` lets each feature raise its own auth error (``CrmAuthError``...)."""
    access = payload.get("access_token")
    if not isinstance(access, str) or not access:
        raise error_cls(error_code(payload) or "no access token")
    refresh = payload.get("refresh_token")
    refresh_token = refresh if isinstance(refresh, str) and refresh else None
    if require_refresh and not refresh_token:
        raise error_cls(error_code(payload) or "no refresh token")
    # Zoho names the API host ``api_domain``; Salesforce names it ``instance_url``.
    api_domain = payload.get("api_domain") or payload.get("instance_url")
    return TokenGrant(
        access_token=access,
        refresh_token=refresh_token,
        expires_in=grant_expires_in(payload, default_expires_in, error_cls),
        api_domain=api_domain if isinstance(api_domain, str) and api_domain else None,
        scopes=grant_scopes(payload),
    )


def pkce_pair() -> tuple[str, str]:
    """A PKCE ``(code_verifier, S256 code_challenge)`` pair (RFC 7636)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


class FormOAuthClient:
    """Posts form-encoded token requests. Subclasses add the vendor's endpoints."""

    auth_error: type = IntegrationAuthError

    def __init__(self, client_factory=None):
        self._client_factory = client_factory or make_client

    def allow_api_domain(self, url: str) -> str:
        """Check an API host a token response named. Raises ValueError when it isn't one of ours."""
        raise ValueError("this integration does not name an API host")

    async def _post(self, url: str, form: dict) -> dict:
        # Network and HTTP errors become an auth error with no request body,
        # so a log of this exception cannot contain the client secret.
        try:
            response = await send(self._client_factory, "POST", url, form=form)
        except IntegrationAuthError:
            raise
        except Exception:
            raise self.auth_error("token request failed") from None
        payload = read_json(response)
        if response.status_code != 200:
            raise self.auth_error(error_code(payload) or f"token endpoint {response.status_code}")
        return payload
