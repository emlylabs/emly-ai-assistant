"""Admin setup for a bot's Zendesk, Freshdesk and Zoho Desk connections.

Zendesk and Freshdesk take an API token, which is checked against the
helpdesk as soon as it is saved. Zoho Desk takes the admin's own Zoho
client id and secret, then an OAuth sign-in, then an organization and
department. The redirect URL is computed here and shown on the page.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from channels.auth.state import issue, validate_redirect_to
from helpdesk.contracts import HelpdeskError
from helpdesk.factory import HelpdeskProviderFactory
from helpdesk.oauth import ZohoDeskOAuth
from helpdesk.providers import API_TOKEN, PROVIDERS, ZOHO_DESK, catalog, descriptor, oauth_redirect_uri
from models.admin_users import AdminUserModel
from models.helpdesk_connections import HelpdeskConnections, to_public
from routes.admin_bot_channels import WRITE_ROLES, _resolve_bot_for_admin
from services.audit import audit
from services.auth.dependencies import get_admin

log = logging.getLogger(__name__)
router = APIRouter()


class SaveHelpdeskCredentials(BaseModel):
    # API-token helpdesks
    subdomain: str | None = Field(default=None, max_length=255)
    account_email: str | None = Field(default=None, max_length=320)
    api_token: str | None = Field(default=None, max_length=512)
    # OAuth helpdesks
    client_id: str | None = Field(default=None, max_length=512)
    client_secret: str | None = Field(default=None, max_length=2048)
    data_center: str | None = Field(default=None, max_length=16)


class SaveZohoDeskSettings(BaseModel):
    org_id: str = Field(min_length=1, max_length=32)
    department_id: str | None = Field(default=None, max_length=32)


def _provider(provider: str) -> str:
    if provider not in PROVIDERS:
        raise HTTPException(status_code=404, detail="unknown helpdesk")
    return provider


def _row_or_404(bot_id: str, provider: str):
    row = HelpdeskConnections.get(bot_id, provider)
    if row is None:
        raise HTTPException(status_code=404, detail="This helpdesk is not set up")
    return row


async def _verify(row) -> None:
    """Check the stored credentials against the helpdesk and record the outcome on the row."""
    try:
        await HelpdeskProviderFactory.instance().build(row).verify()
    except HelpdeskError as exc:
        HelpdeskConnections.record_error(row.id, str(exc))
        return
    except Exception:
        HelpdeskConnections.record_error(row.id, "could not reach the helpdesk")
        log.exception("helpdesk verify failed provider=%s bot=%s", row.provider, row.bot_id)
        return
    HelpdeskConnections.mark_connected(row.id)


@router.get("/helpdesk/providers")
def helpdesk_providers(_admin: AdminUserModel = Depends(get_admin)):
    """Credential fields, redirect URL, scopes, and setup steps for the in-app guide."""
    return catalog()


@router.get("/bots/{slug}/helpdesk")
def list_helpdesk(slug: str, admin: AdminUserModel = Depends(get_admin)):
    bot = _resolve_bot_for_admin(slug, admin)
    return [to_public(row) for row in HelpdeskConnections.list_for_bot(bot.id)]


@router.put("/bots/{slug}/helpdesk/{provider}")
async def save_helpdesk(
    slug: str,
    provider: str,
    body: SaveHelpdeskCredentials,
    admin: AdminUserModel = Depends(get_admin),
):
    provider = _provider(provider)
    bot = _resolve_bot_for_admin(slug, admin, allowed_roles=WRITE_ROLES)
    try:
        if descriptor(provider).auth_type == API_TOKEN:
            HelpdeskConnections.save_api_token(
                bot.id, provider,
                subdomain=body.subdomain, api_token=body.api_token, account_email=body.account_email,
            )
        else:
            HelpdeskConnections.save_oauth_client(
                bot.id, provider,
                client_id=body.client_id, client_secret=body.client_secret, data_center=body.data_center,
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    audit(
        "helpdesk.credentials_saved",
        admin_id=admin.id,
        bot_id=bot.id,
        payload={"provider": provider, "subdomain": body.subdomain, "data_center": body.data_center},
    )
    row = HelpdeskConnections.get(bot.id, provider)
    if row.auth_type == API_TOKEN:
        await _verify(row)
        row = HelpdeskConnections.get(bot.id, provider)
    return to_public(row)


@router.post("/bots/{slug}/helpdesk/{provider}/test")
async def test_helpdesk(slug: str, provider: str, admin: AdminUserModel = Depends(get_admin)):
    """Check the saved credentials again and report the result on the connection."""
    provider = _provider(provider)
    bot = _resolve_bot_for_admin(slug, admin, allowed_roles=WRITE_ROLES)
    row = _row_or_404(bot.id, provider)
    if row.auth_type != API_TOKEN and not row.refresh_token_encrypted:
        raise HTTPException(status_code=400, detail="Connect first")
    await _verify(row)
    return to_public(HelpdeskConnections.get(bot.id, provider))


@router.post("/bots/{slug}/helpdesk/{provider}/oauth/start")
def start_helpdesk_oauth(slug: str, provider: str, admin: AdminUserModel = Depends(get_admin)):
    provider = _provider(provider)
    if provider != ZOHO_DESK:
        raise HTTPException(status_code=400, detail="This helpdesk uses an API token, not a sign-in")
    bot = _resolve_bot_for_admin(slug, admin, allowed_roles=WRITE_ROLES)
    row = HelpdeskConnections.get(bot.id, provider)
    if row is None or not row.client_secret_encrypted:
        raise HTTPException(status_code=400, detail="Save a client id and client secret first")
    if not row.accounts_server:
        raise HTTPException(status_code=400, detail="Choose a Zoho data center and save it")
    try:
        state = issue({
            "purpose": "helpdesk",
            "bot_id": bot.id,
            "provider": provider,
            "redirect_to": validate_redirect_to(f"/bots/{bot.slug}/helpdesk"),
        })
        url = ZohoDeskOAuth().authorize_url(
            client_id=row.client_id,
            redirect_uri=oauth_redirect_uri(provider),
            state=state,
            accounts_server=row.accounts_server,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    log.info("helpdesk oauth start provider=%s bot=%s", provider, bot.id)
    return {"authorize_url": url}


def _connected_zoho_desk(bot_id: str):
    row = _row_or_404(bot_id, ZOHO_DESK)
    if not row.refresh_token_encrypted:
        raise HTTPException(status_code=400, detail="Connect Zoho Desk first")
    return row


@router.get("/bots/{slug}/helpdesk/zoho_desk/organizations")
async def zoho_desk_organizations(slug: str, admin: AdminUserModel = Depends(get_admin)):
    bot = _resolve_bot_for_admin(slug, admin, allowed_roles=WRITE_ROLES)
    row = _connected_zoho_desk(bot.id)
    try:
        return await HelpdeskProviderFactory.instance().directory(row).organizations()
    except HelpdeskError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@router.get("/bots/{slug}/helpdesk/zoho_desk/departments")
async def zoho_desk_departments(
    slug: str,
    org_id: str = Query(min_length=1, max_length=32),
    admin: AdminUserModel = Depends(get_admin),
):
    bot = _resolve_bot_for_admin(slug, admin, allowed_roles=WRITE_ROLES)
    row = _connected_zoho_desk(bot.id)
    if not org_id.isdigit():
        raise HTTPException(status_code=400, detail="organization is not valid")
    try:
        return await HelpdeskProviderFactory.instance().directory(row, org_id).departments()
    except HelpdeskError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@router.put("/bots/{slug}/helpdesk/zoho_desk/settings")
async def save_zoho_desk_settings(
    slug: str,
    body: SaveZohoDeskSettings,
    admin: AdminUserModel = Depends(get_admin),
):
    bot = _resolve_bot_for_admin(slug, admin, allowed_roles=WRITE_ROLES)
    row = _connected_zoho_desk(bot.id)
    try:
        HelpdeskConnections.save_zoho_desk_settings(row.id, org_id=body.org_id, department_id=body.department_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    audit(
        "helpdesk.settings_saved",
        admin_id=admin.id,
        bot_id=bot.id,
        payload={"provider": ZOHO_DESK, "org_id": body.org_id, "department_id": body.department_id},
    )
    row = HelpdeskConnections.get(bot.id, ZOHO_DESK)
    if row.department_id:
        await _verify(row)
    return to_public(HelpdeskConnections.get(bot.id, ZOHO_DESK))


@router.delete("/bots/{slug}/helpdesk/{provider}")
def disconnect_helpdesk(slug: str, provider: str, admin: AdminUserModel = Depends(get_admin)):
    provider = _provider(provider)
    bot = _resolve_bot_for_admin(slug, admin, allowed_roles=WRITE_ROLES)
    HelpdeskConnections.disconnect(bot.id, provider)
    audit("helpdesk.disconnected", admin_id=admin.id, bot_id=bot.id, payload={"provider": provider})
    return {"status": "disconnected"}
