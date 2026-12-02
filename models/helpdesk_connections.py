"""One Zendesk, Freshdesk or Zoho Desk connection per bot, and the tickets Emly opened.

API tokens, client secrets, access tokens and refresh tokens are
Fernet-sealed. Everything else is plain so the admin page can show status
without decrypting a secret. ``to_public`` is the only shape that leaves
this module.

``helpdesk_ticket`` remembers the last ticket Emly opened for a requester
on a connection, so a second submission adds a note to it instead of
opening another. The requester is stored as a keyed hash of their email,
not the email itself.

``helpdesk_session_ticket`` remembers the ticket a chat already has on a
connection, so a form ticket and the conversation ticket from the same
chat become one ticket.
"""
from __future__ import annotations

import hashlib
import hmac
import uuid
from datetime import datetime
from typing import Optional

from peewee import CharField, DateTimeField, IntegerField, Model, TextField

from db.db import DB
from helpdesk.providers import (
    API_TOKEN,
    DESCRIPTORS,
    FRESHDESK_SUFFIX,
    OAUTH,
    PROVIDERS,
    ZENDESK,
    ZENDESK_SUFFIX,
    ZOHO_DESK,
    descriptor,
    normalize_subdomain,
    scope_string,
)
from integrations.common.contact_fields import looks_like_email
from integrations.common.zoho import zoho_accounts_server
from services.secrets import derive_key, encrypt


class HelpdeskConnection(Model):
    id = CharField(max_length=64, primary_key=True)
    bot_id = CharField(max_length=255)
    provider = CharField(max_length=32)
    auth_type = CharField(max_length=16)
    status = CharField(max_length=32, default="pending")
    # API-token helpdesks (Zendesk, Freshdesk)
    subdomain = CharField(max_length=63, null=True)
    account_email = CharField(max_length=320, null=True)
    api_token_encrypted = TextField(null=True)
    # OAuth helpdesks (Zoho Desk)
    client_id = CharField(max_length=512, null=True)
    client_secret_encrypted = TextField(null=True)
    data_center = CharField(max_length=16, null=True)
    accounts_server = CharField(max_length=255, null=True)
    api_domain = CharField(max_length=255, null=True)
    org_id = CharField(max_length=32, null=True)
    department_id = CharField(max_length=32, null=True)
    scopes = TextField(null=True)
    access_token_encrypted = TextField(null=True)
    refresh_token_encrypted = TextField(null=True)
    token_issued_at = DateTimeField(null=True)
    expires_in = IntegerField(null=True)
    expires_at = DateTimeField(null=True)
    last_error = TextField(null=True)
    created_at = DateTimeField()
    updated_at = DateTimeField()

    class Meta:
        database = DB
        table_name = "helpdesk_connection"
        indexes = ((("bot_id", "provider"), True),)


class HelpdeskTicket(Model):
    id = CharField(max_length=64, primary_key=True)
    bot_id = CharField(max_length=255)
    connection_id = CharField(max_length=64)
    requester_key = CharField(max_length=64)
    ticket_id = CharField(max_length=32)
    created_at = DateTimeField()
    updated_at = DateTimeField()

    class Meta:
        database = DB
        table_name = "helpdesk_ticket"
        indexes = ((("connection_id", "requester_key"), True),)


class HelpdeskSessionTicket(Model):
    id = CharField(max_length=64, primary_key=True)
    bot_id = CharField(max_length=255)
    connection_id = CharField(max_length=64)
    session_id = CharField(max_length=255)
    ticket_id = CharField(max_length=32)
    created_at = DateTimeField()
    updated_at = DateTimeField()

    class Meta:
        database = DB
        table_name = "helpdesk_session_ticket"
        indexes = ((("connection_id", "session_id"), True),)


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _credential(value: Optional[str], field: str, limit: int) -> str:
    text = (value or "").strip()
    if not text or any(ch.isspace() for ch in text) or len(text) > limit:
        raise ValueError(f"{field} is not valid")
    return text


def _digits(value: Optional[str], field: str) -> str:
    text = (value or "").strip()
    if not text.isdigit() or len(text) > 32:
        raise ValueError(f"{field} is not valid")
    return text


def to_public(row: HelpdeskConnection) -> dict:
    """Admin-facing connection. No API token, secret, access token or refresh token."""
    return {
        "provider": row.provider,
        "name": DESCRIPTORS[row.provider].name if row.provider in DESCRIPTORS else row.provider,
        "auth_type": row.auth_type,
        "status": row.status,
        "subdomain": row.subdomain,
        "account_email": row.account_email,
        "has_token": bool(row.api_token_encrypted),
        "client_id": row.client_id,
        "has_secret": bool(row.client_secret_encrypted),
        "data_center": row.data_center,
        "authorized": bool(row.refresh_token_encrypted),
        "org_id": row.org_id,
        "department_id": row.department_id,
        "ready": _ready(row),
        "expires_at": _iso(row.expires_at),
        "last_error": row.last_error,
    }


def _ready(row: HelpdeskConnection) -> bool:
    """Whether a form submission would reach this helpdesk."""
    if row.status not in ("connected", "error"):
        return False
    if row.auth_type == API_TOKEN:
        return bool(row.api_token_encrypted and row.subdomain)
    return bool(row.refresh_token_encrypted and row.org_id and row.department_id)


class HelpdeskConnectionsTable:
    """Repository for ``helpdesk_connection``. Also the ``TokenStore`` for Zoho Desk refreshes."""

    def __init__(self, db):
        self.db = db
        db.create_tables([HelpdeskConnection, HelpdeskTicket, HelpdeskSessionTicket])

    # --- reads -------------------------------------------------------------

    def get(self, bot_id: str, provider: str) -> Optional[HelpdeskConnection]:
        return HelpdeskConnection.get_or_none(
            (HelpdeskConnection.bot_id == bot_id) & (HelpdeskConnection.provider == provider)
        )

    def get_row(self, connection_id: str) -> Optional[HelpdeskConnection]:
        return HelpdeskConnection.get_or_none(HelpdeskConnection.id == connection_id)

    def list_for_bot(self, bot_id: str) -> list:
        return list(
            HelpdeskConnection.select()
            .where((HelpdeskConnection.bot_id == bot_id) & HelpdeskConnection.provider.in_(list(PROVIDERS)))
            .order_by(HelpdeskConnection.provider)
        )

    def _syncable(self, bot_id: str, providers: tuple):
        token_ready = (
            (HelpdeskConnection.auth_type == API_TOKEN)
            & HelpdeskConnection.api_token_encrypted.is_null(False)
            & (HelpdeskConnection.api_token_encrypted != "")
            & HelpdeskConnection.subdomain.is_null(False)
        )
        oauth_ready = (
            (HelpdeskConnection.auth_type == OAUTH)
            & HelpdeskConnection.refresh_token_encrypted.is_null(False)
            & (HelpdeskConnection.refresh_token_encrypted != "")
            & HelpdeskConnection.org_id.is_null(False)
            & HelpdeskConnection.department_id.is_null(False)
        )
        allowed = [p for p in providers if p in PROVIDERS]
        return HelpdeskConnection.select().where(
            (HelpdeskConnection.bot_id == bot_id)
            & HelpdeskConnection.provider.in_(allowed)
            & HelpdeskConnection.status.in_(("connected", "error"))
            & (token_ready | oauth_ready)
        )

    def list_syncable(self, bot_id: str, providers: tuple) -> list:
        """Connections a ticket can go to, limited to ``providers``. Empty means none."""
        if not providers:
            return []
        return list(self._syncable(bot_id, providers))

    def has_syncable(self, bot_id: str, providers: tuple) -> bool:
        if not providers:
            return False
        return self._syncable(bot_id, providers).exists()

    # --- credentials -------------------------------------------------------

    def _upsert(self, bot_id: str, provider: str, fields: dict) -> str:
        now = datetime.utcnow()
        fields = {**fields, "updated_at": now}
        row = self.get(bot_id, provider)
        if row is not None:
            HelpdeskConnection.update(**fields).where(HelpdeskConnection.id == row.id).execute()
            return row.id
        new_id = str(uuid.uuid4())
        HelpdeskConnection.create(id=new_id, bot_id=bot_id, provider=provider, created_at=now, **fields)
        return new_id

    def save_api_token(
        self,
        bot_id: str,
        provider: str,
        *,
        subdomain: Optional[str],
        api_token: Optional[str],
        account_email: Optional[str] = None,
    ) -> str:
        """Save Zendesk or Freshdesk credentials as ``pending``. The caller verifies them next.

        A blank ``api_token`` keeps the stored one, so an admin can fix the
        subdomain without pasting the token again.
        """
        if descriptor(provider).auth_type != API_TOKEN:
            raise ValueError("this helpdesk does not use an API token")
        suffix = ZENDESK_SUFFIX if provider == ZENDESK else FRESHDESK_SUFFIX
        clean_subdomain = normalize_subdomain(subdomain or "", suffix)
        email = None
        if provider == ZENDESK:
            email = (account_email or "").strip()
            if not looks_like_email(email):
                raise ValueError("agent email is not valid")
        row = self.get(bot_id, provider)
        if api_token and api_token.strip():
            sealed = encrypt(_credential(api_token, "API token", 512))
        elif row is not None and row.api_token_encrypted:
            sealed = row.api_token_encrypted
        else:
            raise ValueError("API token is required")
        return self._upsert(bot_id, provider, {
            "auth_type": API_TOKEN,
            "status": "pending",
            "subdomain": clean_subdomain,
            "account_email": email,
            "api_token_encrypted": sealed,
            "last_error": None,
        })

    def save_oauth_client(
        self,
        bot_id: str,
        provider: str,
        *,
        client_id: Optional[str],
        client_secret: Optional[str],
        data_center: Optional[str],
    ) -> str:
        """Save Zoho Desk app credentials and drop any tokens. The admin connects again after this."""
        if descriptor(provider).auth_type != OAUTH:
            raise ValueError("this helpdesk does not use OAuth")
        clean_id = _credential(client_id, "client id", 512)
        row = self.get(bot_id, provider)
        if client_secret and client_secret.strip():
            sealed = encrypt(_credential(client_secret, "client secret", 2048))
        elif row is not None and row.client_secret_encrypted:
            sealed = row.client_secret_encrypted
        else:
            raise ValueError("client secret is required")
        center = (data_center or "").strip().lower()
        accounts = zoho_accounts_server(center)
        return self._upsert(bot_id, provider, {
            "auth_type": OAUTH,
            "status": "pending",
            "client_id": clean_id,
            "client_secret_encrypted": sealed,
            "data_center": center,
            "accounts_server": accounts,
            "scopes": scope_string(provider),
            "access_token_encrypted": None,
            "refresh_token_encrypted": None,
            "token_issued_at": None,
            "expires_in": None,
            "expires_at": None,
            "api_domain": None,
            "org_id": None,
            "department_id": None,
            "last_error": None,
        })

    def save_tokens(
        self,
        connection_id: str,
        *,
        access_token: str,
        refresh_token: str,
        issued_at: datetime,
        expires_in: int,
        expires_at: datetime,
        api_domain: Optional[str] = None,
        scopes: Optional[str] = None,
        accounts_server: Optional[str] = None,
        data_center: Optional[str] = None,
    ) -> None:
        if not access_token or not refresh_token:
            raise ValueError("access token and refresh token are required")
        fields = {
            "access_token_encrypted": encrypt(access_token),
            "refresh_token_encrypted": encrypt(refresh_token),
            "token_issued_at": issued_at,
            "expires_in": int(expires_in),
            "expires_at": expires_at,
            "status": "connected",
            "last_error": None,
            "updated_at": datetime.utcnow(),
        }
        if api_domain:
            fields["api_domain"] = api_domain
        if scopes:
            fields["scopes"] = scopes
        if accounts_server:
            fields["accounts_server"] = accounts_server
        if data_center:
            fields["data_center"] = data_center
        HelpdeskConnection.update(**fields).where(HelpdeskConnection.id == connection_id).execute()

    def save_zoho_desk_settings(self, connection_id: str, *, org_id: Optional[str], department_id: Optional[str]) -> None:
        """The organization and department new Zoho Desk tickets go to. A blank department clears it."""
        fields = {"org_id": _digits(org_id, "organization"), "updated_at": datetime.utcnow()}
        fields["department_id"] = _digits(department_id, "department") if (department_id or "").strip() else None
        HelpdeskConnection.update(**fields).where(
            (HelpdeskConnection.id == connection_id) & (HelpdeskConnection.provider == ZOHO_DESK)
        ).execute()

    # --- status ------------------------------------------------------------

    def record_error(self, connection_id: str, message: str) -> None:
        """Mark the connection failed without dropping credentials. A later sync tries again."""
        HelpdeskConnection.update(
            status="error",
            last_error=(message or "helpdesk request failed")[:300],
            updated_at=datetime.utcnow(),
        ).where(HelpdeskConnection.id == connection_id).execute()

    def mark_connected(self, connection_id: str) -> None:
        HelpdeskConnection.update(
            status="connected",
            last_error=None,
            updated_at=datetime.utcnow(),
        ).where(HelpdeskConnection.id == connection_id).execute()

    mark_synced = mark_connected

    def disconnect(self, bot_id: str, provider: str) -> bool:
        row = self.get(bot_id, provider)
        if row is None:
            return False
        with DB.atomic():
            HelpdeskTicket.delete().where(HelpdeskTicket.connection_id == row.id).execute()
            HelpdeskSessionTicket.delete().where(HelpdeskSessionTicket.connection_id == row.id).execute()
            HelpdeskConnection.delete().where(HelpdeskConnection.id == row.id).execute()
        return True


def requester_key(email: str) -> str:
    """A keyed hash of the email, so the ledger never stores the address itself."""
    normalized = (email or "").strip().lower().encode("utf-8")
    return hmac.new(derive_key("helpdesk-requester-v1"), normalized, hashlib.sha256).hexdigest()


class HelpdeskTicketsTable:
    """The ``TicketLedger``: the last ticket Emly opened per requester and connection."""

    def last_ticket(self, connection_id: str, email: str) -> Optional[str]:
        row = HelpdeskTicket.get_or_none(
            (HelpdeskTicket.connection_id == connection_id)
            & (HelpdeskTicket.requester_key == requester_key(email))
        )
        return row.ticket_id if row else None

    def remember(self, bot_id: str, connection_id: str, email: str, ticket_id: str) -> None:
        key = requester_key(email)
        now = datetime.utcnow()
        updated = HelpdeskTicket.update(ticket_id=ticket_id, updated_at=now).where(
            (HelpdeskTicket.connection_id == connection_id) & (HelpdeskTicket.requester_key == key)
        ).execute()
        if not updated:
            HelpdeskTicket.create(
                id=str(uuid.uuid4()), bot_id=bot_id, connection_id=connection_id,
                requester_key=key, ticket_id=ticket_id, created_at=now, updated_at=now,
            )

    def touch(self, connection_id: str, email: str) -> None:
        HelpdeskTicket.update(updated_at=datetime.utcnow()).where(
            (HelpdeskTicket.connection_id == connection_id)
            & (HelpdeskTicket.requester_key == requester_key(email))
        ).execute()

    def purge_older_than(self, bot_id: str, cutoff: datetime) -> int:
        return HelpdeskTicket.delete().where(
            (HelpdeskTicket.bot_id == bot_id) & (HelpdeskTicket.updated_at < cutoff)
        ).execute()


class HelpdeskSessionTicketsTable:
    """The ``SessionLedger``: which ticket a chat already has on a connection."""

    def ticket_for(self, connection_id: str, session_id: str) -> Optional[str]:
        if not session_id:
            return None
        row = HelpdeskSessionTicket.get_or_none(
            (HelpdeskSessionTicket.connection_id == connection_id) & (HelpdeskSessionTicket.session_id == session_id)
        )
        return row.ticket_id if row else None

    def remember(self, bot_id: str, connection_id: str, session_id: str, ticket_id: str) -> None:
        if not session_id:
            return
        now = datetime.utcnow()
        updated = HelpdeskSessionTicket.update(ticket_id=ticket_id, updated_at=now).where(
            (HelpdeskSessionTicket.connection_id == connection_id) & (HelpdeskSessionTicket.session_id == session_id)
        ).execute()
        if not updated:
            HelpdeskSessionTicket.create(
                id=str(uuid.uuid4()), bot_id=bot_id, connection_id=connection_id,
                session_id=session_id, ticket_id=ticket_id, created_at=now, updated_at=now,
            )

    def purge_older_than(self, bot_id: str, cutoff: datetime) -> int:
        return HelpdeskSessionTicket.delete().where(
            (HelpdeskSessionTicket.bot_id == bot_id) & (HelpdeskSessionTicket.updated_at < cutoff)
        ).execute()


HelpdeskConnections = HelpdeskConnectionsTable(DB)
HelpdeskTickets = HelpdeskTicketsTable()
HelpdeskSessionTickets = HelpdeskSessionTicketsTable()
