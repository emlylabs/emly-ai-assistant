"""Build a helpdesk adapter, with its auth strategy, for one stored connection.

Builders are registered per provider id (Registry), so adding a helpdesk
means registering a builder; ``build`` never branches on vendor names.
"""
from __future__ import annotations

import threading
from typing import Callable

from cryptography.fernet import InvalidToken

from helpdesk.auth import AuthStrategy, BasicTokenAuth, ZohoOAuthAuth
from helpdesk.contracts import HelpdeskAuthError, HelpdeskError
from helpdesk.freshdesk import FreshdeskAdapter
from helpdesk.oauth import ZohoDeskOAuth
from helpdesk.providers import FRESHDESK, ZENDESK, ZOHO_DESK, zoho_desk_origin
from helpdesk.token_proxy import HelpdeskTokenSource, HelpdeskTokenProxy
from helpdesk.zendesk import ZendeskAdapter
from helpdesk.zoho_desk import ZohoDeskAdapter, ZohoDeskDirectory
from integrations.common.http import make_client
from services.secrets import decrypt

Builder = Callable[[object, Callable], object]


def _api_token(row) -> str:
    try:
        token = decrypt(row.api_token_encrypted)
    except InvalidToken:
        token = None
    if not token:
        raise HelpdeskAuthError("stored API token cannot be read. Save it again")
    return token


def zendesk_auth(row) -> AuthStrategy:
    return BasicTokenAuth(f"{row.account_email}/token", _api_token(row))


def freshdesk_auth(row) -> AuthStrategy:
    return BasicTokenAuth(_api_token(row), "X")


def zoho_desk_auth(row, client_factory) -> AuthStrategy:
    oauth = ZohoDeskOAuth(client_factory=client_factory)
    return ZohoOAuthAuth(HelpdeskTokenProxy(row.id, HelpdeskTokenSource(row.id, oauth)))


def _build_zendesk(row, client_factory):
    return ZendeskAdapter(zendesk_auth(row), row.subdomain, client_factory=client_factory)


def _build_freshdesk(row, client_factory):
    return FreshdeskAdapter(freshdesk_auth(row), row.subdomain, client_factory=client_factory)


def _build_zoho_desk(row, client_factory):
    if not row.org_id or not row.department_id:
        raise HelpdeskError("Choose a Zoho Desk organization and department")
    return ZohoDeskAdapter(
        zoho_desk_auth(row, client_factory),
        zoho_desk_origin(row.data_center),
        row.org_id,
        row.department_id,
        client_factory=client_factory,
    )


class HelpdeskProviderFactory:
    """Singleton registry of builders keyed by provider id."""

    _instance = None
    _guard = threading.Lock()

    def __init__(self, client_factory=None):
        self._clients = client_factory or make_client
        self._builders: dict[str, Builder] = {}

    @classmethod
    def instance(cls) -> "HelpdeskProviderFactory":
        if cls._instance is None:
            with cls._guard:
                if cls._instance is None:
                    cls._instance = cls.with_defaults()
        return cls._instance

    @classmethod
    def with_defaults(cls, client_factory=None) -> "HelpdeskProviderFactory":
        factory = cls(client_factory)
        factory.register(ZENDESK, _build_zendesk)
        factory.register(FRESHDESK, _build_freshdesk)
        factory.register(ZOHO_DESK, _build_zoho_desk)
        return factory

    def register(self, provider: str, builder: Builder) -> None:
        self._builders[provider] = builder

    def build(self, row):
        """The ``HelpdeskProvider`` (also a ``ConnectionVerifier``) for ``row``."""
        builder = self._builders.get(getattr(row, "provider", None))
        if builder is None:
            raise HelpdeskError("unknown helpdesk")
        try:
            return builder(row, self._clients)
        except ValueError as exc:
            raise HelpdeskError(str(exc)) from None

    def directory(self, row, org_id: str | None = None) -> ZohoDeskDirectory:
        """Zoho Desk organizations and departments for the admin picker."""
        if getattr(row, "provider", None) != ZOHO_DESK:
            raise HelpdeskError("only Zoho Desk has organizations")
        try:
            return ZohoDeskDirectory(
                zoho_desk_auth(row, self._clients),
                zoho_desk_origin(row.data_center),
                org_id,
                client_factory=self._clients,
            )
        except ValueError as exc:
            raise HelpdeskError(str(exc)) from None
