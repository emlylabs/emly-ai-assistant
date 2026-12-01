"""Zoho platform facts and OAuth, shared by Zoho CRM and Zoho Desk.

Every Zoho product signs in through the same per-data-center accounts
server. Only the scopes and the product API host differ, so the products
subclass ``ZohoAccountsOAuth`` and pass their own scopes.
"""
from __future__ import annotations

from typing import Optional
from urllib.parse import quote, urlencode, urlsplit

from integrations.common.oauth import FormOAuthClient, TokenGrant, parse_grant

# (id, label, accounts host). The client secret belongs to one data center.
ZOHO_DATA_CENTERS = (
    ("us", "United States", "https://accounts.zoho.com"),
    ("eu", "European Union", "https://accounts.zoho.eu"),
    ("in", "India", "https://accounts.zoho.in"),
    ("au", "Australia", "https://accounts.zoho.com.au"),
    ("jp", "Japan", "https://accounts.zoho.jp"),
    ("ca", "Canada", "https://accounts.zohocloud.ca"),
    ("sa", "Saudi Arabia", "https://accounts.zoho.sa"),
    ("cn", "China", "https://accounts.zoho.com.cn"),
)

ZOHO_ACCOUNTS = {dc_id: host for dc_id, _label, host in ZOHO_DATA_CENTERS}

ZOHO_API_DOMAINS = {
    "us": "https://www.zohoapis.com",
    "eu": "https://www.zohoapis.eu",
    "in": "https://www.zohoapis.in",
    "au": "https://www.zohoapis.com.au",
    "jp": "https://www.zohoapis.jp",
    "ca": "https://www.zohoapis.ca",
    "sa": "https://www.zohoapis.sa",
    "cn": "https://www.zohoapis.com.cn",
}

ZOHO_LOCATIONS = frozenset(ZOHO_ACCOUNTS)

_ZOHO_ACCOUNT_HOSTS = {urlsplit(host).hostname for host in ZOHO_ACCOUNTS.values()}
_ZOHO_API_HOSTS = {urlsplit(host).hostname for host in ZOHO_API_DOMAINS.values()}


def zoho_accounts_server(data_center: str) -> str:
    try:
        return ZOHO_ACCOUNTS[data_center]
    except KeyError:
        raise ValueError("unknown Zoho data center") from None


def zoho_api_domain_for_location(location: str) -> str:
    try:
        return ZOHO_API_DOMAINS[location.strip().lower()]
    except KeyError:
        raise ValueError("unknown Zoho location") from None


def known_origin(url: str, known_hosts: set, canonical: dict) -> str:
    """The canonical origin for ``url`` when its host is in ``known_hosts``, else ValueError."""
    parsed = urlsplit((url or "").strip())
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or host not in known_hosts
    ):
        raise ValueError("host is not an allowlisted Zoho host")
    for origin in canonical.values():
        if urlsplit(origin).hostname == host:
            return origin
    raise ValueError("host is not an allowlisted Zoho host")


def allow_zoho_accounts(url: str) -> str:
    """Return the canonical accounts origin, or raise. The caller's port and path are dropped."""
    return known_origin(url, _ZOHO_ACCOUNT_HOSTS, ZOHO_ACCOUNTS)


def allow_zoho_api_domain(url: str) -> str:
    """Return the canonical API origin, or raise."""
    return known_origin(url, _ZOHO_API_HOSTS, ZOHO_API_DOMAINS)


def zoho_location(value: str) -> Optional[str]:
    """The data-center id Zoho sent back on the callback (``location``), or None."""
    location = (value or "").strip().lower()
    return location if location in ZOHO_LOCATIONS else None


class ZohoAccountsOAuth(FormOAuthClient):
    """Authorization-code flow against a Zoho accounts server.

    Subclasses set ``default_scopes`` (and ``auth_error``) for their product.
    """

    default_scopes: tuple = ()

    def __init__(self, client_factory=None, scopes: Optional[tuple] = None):
        super().__init__(client_factory)
        self._scopes = tuple(scopes if scopes is not None else self.default_scopes)

    def allow_api_domain(self, url: str) -> str:
        return allow_zoho_api_domain(url)

    def _grant(self, payload: dict, *, require_refresh: bool) -> TokenGrant:
        return parse_grant(payload, require_refresh=require_refresh, error_cls=self.auth_error)

    def authorize_url(self, *, client_id: str, redirect_uri: str, state: str, accounts_server: str) -> str:
        accounts = allow_zoho_accounts(accounts_server)
        query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "scope": ",".join(self._scopes),
                "redirect_uri": redirect_uri,
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
            },
            quote_via=quote,
        )
        return f"{accounts}/oauth/v2/auth?{query}"

    async def exchange(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        accounts_server: str,
    ) -> TokenGrant:
        accounts = allow_zoho_accounts(accounts_server)
        payload = await self._post(
            f"{accounts}/oauth/v2/token",
            {
                "grant_type": "authorization_code",
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "code": code,
            },
        )
        return self._grant(payload, require_refresh=True)

    async def refresh(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        accounts_server: Optional[str] = None,
    ) -> TokenGrant:
        # Zoho often omits refresh_token on refresh. The caller keeps the one it sent.
        accounts = allow_zoho_accounts(accounts_server or "")
        payload = await self._post(
            f"{accounts}/oauth/v2/token",
            {
                "grant_type": "refresh_token",
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
            },
        )
        return self._grant(payload, require_refresh=False)
