"""Browser redirect target for Zoho Desk sign-in.

Unauthenticated on purpose: the provider's browser redirect does not carry
the admin session. The signed ``state`` (purpose ``helpdesk``) is the
credential, so a CRM or channel state cannot be replayed here. The code is
exchanged immediately, and only for the redirect URI this app shows.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Annotated
from urllib.parse import urlencode

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Query
from fastapi.responses import RedirectResponse

from channels.auth.state import verify
from helpdesk.contracts import HelpdeskError
from helpdesk.factory import HelpdeskProviderFactory
from helpdesk.oauth import ZohoDeskOAuth
from helpdesk.providers import ZOHO_DESK, oauth_redirect_uri, scope_string
from integrations.common.errors import IntegrationAuthError
from integrations.common.zoho import allow_zoho_accounts, zoho_location
from models.bots import Bots
from models.helpdesk_connections import HelpdeskConnections
from services.audit import audit
from services.secrets import decrypt

log = logging.getLogger(__name__)
router = APIRouter()

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}[a-z0-9]$")
_OAUTH_PROVIDERS = (ZOHO_DESK,)


def _go(slug: str | None, **query: str) -> RedirectResponse:
    if not slug or not _SLUG_RE.match(slug):
        location = "/"
    else:
        location = f"/bots/{slug}/helpdesk"
    clean = {key: value for key, value in query.items() if value}
    if clean:
        location = f"{location}?{urlencode(clean)}"
    return RedirectResponse(location, status_code=302)


def _accounts(from_callback: str, stored: str | None) -> str:
    """Prefer the accounts host Zoho sent back. A host outside the allowlist is ignored."""
    if from_callback:
        try:
            return allow_zoho_accounts(from_callback)
        except ValueError:
            log.warning("helpdesk oauth ignored an unexpected Zoho accounts host")
    if stored:
        return allow_zoho_accounts(stored)
    raise IntegrationAuthError("Zoho accounts host is missing")


async def _pick_single_org(row_id: str) -> None:
    """When the account has exactly one organization (and it one department), choose them."""
    row = HelpdeskConnections.get_row(row_id)
    factory = HelpdeskProviderFactory.instance()
    try:
        orgs = await factory.directory(row).organizations()
        if len(orgs) != 1:
            return
        org_id = orgs[0]["id"]
        departments = await factory.directory(row, org_id).departments()
        department_id = departments[0]["id"] if len(departments) == 1 else None
        HelpdeskConnections.save_zoho_desk_settings(row_id, org_id=org_id, department_id=department_id)
    except (HelpdeskError, ValueError) as exc:
        log.info("helpdesk oauth could not pre-select a Zoho Desk organization: %s", exc)


@router.get("/helpdesk/{provider}/oauth/callback")
async def helpdesk_oauth_callback(
    provider: str,
    code: str = "",
    state: str = "",
    error: str = "",
    location: str = "",
    accounts_server: Annotated[str, Query(alias="accounts-server")] = "",
):
    if provider not in _OAUTH_PROVIDERS:
        return _go(None, helpdesk_error="state")
    payload = verify(state) if state else None
    if not payload or payload.get("purpose") != "helpdesk" or payload.get("provider") != provider:
        return _go(None, helpdesk_error="state")
    bot = Bots.get_by_id(str(payload.get("bot_id") or ""))
    if bot is None or bot.is_deleted:
        return _go(None, helpdesk_error="state")
    slug = bot.slug
    row = HelpdeskConnections.get(bot.id, provider)
    if row is None:
        return _go(slug, helpdesk_error="missing")
    if error or not code or len(code) > 2048 or any(ch.isspace() for ch in code):
        HelpdeskConnections.record_error(row.id, (error or "missing_code")[:200])
        return _go(slug, helpdesk_error="denied")
    try:
        secret = decrypt(row.client_secret_encrypted)
    except InvalidToken:
        secret = None
    if not secret:
        HelpdeskConnections.record_error(row.id, "stored client secret cannot be read")
        return _go(slug, helpdesk_error="exchange")
    try:
        accounts = _accounts(accounts_server, row.accounts_server)
        oauth = ZohoDeskOAuth()
        grant = await oauth.exchange(
            client_id=row.client_id,
            client_secret=secret,
            code=code,
            redirect_uri=oauth_redirect_uri(provider),
            accounts_server=accounts,
        )
        if not grant.refresh_token:
            raise IntegrationAuthError("no refresh token")
        api_domain = oauth.allow_api_domain(grant.api_domain) if grant.api_domain else None
        now = datetime.utcnow()
        HelpdeskConnections.save_tokens(
            row.id,
            access_token=grant.access_token,
            refresh_token=grant.refresh_token,
            issued_at=now,
            expires_in=grant.expires_in,
            expires_at=now + timedelta(seconds=grant.expires_in),
            api_domain=api_domain,
            scopes=grant.scopes or scope_string(provider),
            accounts_server=accounts,
            data_center=zoho_location(location),
        )
    except (IntegrationAuthError, ValueError) as exc:
        HelpdeskConnections.record_error(row.id, str(exc))
        log.warning("helpdesk oauth exchange failed provider=%s bot=%s error=%s", provider, bot.id, exc)
        return _go(slug, helpdesk_error="exchange")
    except Exception:
        HelpdeskConnections.record_error(row.id, "token exchange failed")
        log.exception("helpdesk oauth exchange failed provider=%s bot=%s", provider, bot.id)
        return _go(slug, helpdesk_error="exchange")
    await _pick_single_org(row.id)
    audit("helpdesk.connected", bot_id=bot.id, payload={"provider": provider})
    log.info("helpdesk connected provider=%s bot=%s", provider, bot.id)
    return _go(slug, helpdesk="connected")
