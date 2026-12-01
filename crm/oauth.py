"""Authorize URL, code exchange, and refresh for Zoho CRM and Salesforce.

The client id and secret come from the bot's connection row, not from
deployment environment variables. The redirect URI is always the one this
app computes; callers cannot pass a different one through to the provider
without going through ``oauth_redirect_uri``.
"""
from __future__ import annotations

from typing import Optional
from urllib.parse import quote, urlencode

from crm.contracts import CrmAuthError
from crm.http import make_client
from crm.providers import (
    SALESFORCE_SCOPES,
    SALESFORCE_TOKEN_SECONDS,
    ZOHO_SCOPES,
    allow_salesforce_instance,
    allow_salesforce_login,
)
from integrations.common.oauth import FormOAuthClient, TokenGrant, parse_grant, pkce_pair
from integrations.common.zoho import ZohoAccountsOAuth

__all__ = ["SalesforceOAuth", "TokenGrant", "ZohoOAuth", "make_client", "pkce_pair"]


def _grant(payload: dict, *, require_refresh: bool, default_expires_in: Optional[int] = None) -> TokenGrant:
    return parse_grant(
        payload,
        require_refresh=require_refresh,
        default_expires_in=default_expires_in,
        error_cls=CrmAuthError,
    )


class _FormOAuth(FormOAuthClient):
    auth_error = CrmAuthError


class ZohoOAuth(ZohoAccountsOAuth):
    """Zoho CRM leads. Zoho Desk subclasses ``ZohoAccountsOAuth`` with its own scopes."""

    auth_error = CrmAuthError
    default_scopes = ZOHO_SCOPES


class SalesforceOAuth(_FormOAuth):
    """Web server flow with PKCE against login.salesforce.com or test.salesforce.com.

    The token response carries ``instance_url`` (the org's API host) and no
    ``expires_in``. A refresh returns a new refresh token only when the org
    turned on rotation; otherwise the caller keeps the one it has.
    """

    def allow_api_domain(self, url: str) -> str:
        return allow_salesforce_instance(url)

    def authorize_url(
        self, *, client_id: str, redirect_uri: str, state: str, accounts_server: str, code_challenge: str
    ) -> str:
        login = allow_salesforce_login(accounts_server)
        query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": " ".join(SALESFORCE_SCOPES),
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            },
            quote_via=quote,
        )
        return f"{login}/services/oauth2/authorize?{query}"

    def _checked(self, grant: TokenGrant) -> TokenGrant:
        if not grant.api_domain:
            raise CrmAuthError("no instance_url")
        try:
            instance = allow_salesforce_instance(grant.api_domain)
        except ValueError:
            raise CrmAuthError("token response named an unexpected API host") from None
        return TokenGrant(
            access_token=grant.access_token,
            refresh_token=grant.refresh_token,
            expires_in=grant.expires_in,
            api_domain=instance,
            scopes=grant.scopes,
        )

    async def exchange(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        accounts_server: str,
        code_verifier: str,
    ) -> TokenGrant:
        login = allow_salesforce_login(accounts_server)
        payload = await self._post(
            f"{login}/services/oauth2/token",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
            },
        )
        return self._checked(
            _grant(payload, require_refresh=True, default_expires_in=SALESFORCE_TOKEN_SECONDS)
        )

    async def refresh(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        accounts_server: Optional[str] = None,
    ) -> TokenGrant:
        login = allow_salesforce_login(accounts_server or "")
        payload = await self._post(
            f"{login}/services/oauth2/token",
            {
                "grant_type": "refresh_token",
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
            },
        )
        return self._checked(
            _grant(payload, require_refresh=False, default_expires_in=SALESFORCE_TOKEN_SECONDS)
        )
