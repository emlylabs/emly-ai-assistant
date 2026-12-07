"""The shared token proxy, bound to CRM connections and ``CrmAuthError``.

See ``integrations.common.token_proxy`` for the expiry and refresh rules.
"""
from __future__ import annotations

from crm.contracts import CrmAuthError
from integrations.common import token_proxy as _shared
from integrations.common.token_proxy import (
    REFRESH_LEEWAY_SECONDS,
    TokenRecord,
    TokenSource,
    token_is_due,
)

__all__ = [
    "REFRESH_LEEWAY_SECONDS",
    "ConnectionTokenSource",
    "RefreshingTokenProxy",
    "TokenRecord",
    "TokenSource",
    "token_is_due",
]


class RefreshingTokenProxy(_shared.RefreshingTokenProxy):
    auth_error = CrmAuthError


class ConnectionTokenSource(_shared.ConnectionTokenSource):
    """One ``crm_connection`` row and that vendor's OAuth client."""

    auth_error = CrmAuthError
    gone_message = "CRM connection is gone"
    unreadable_message = "stored CRM token cannot be read"
    incomplete_message = "CRM credentials are incomplete"
    invalid_grant_message = (
        "The CRM no longer accepts this connection (invalid_grant). Click Connect to sign in again."
    )

    def __init__(self, connection_id: str, oauth, store=None):
        if store is None:
            from models.crm_connections import CrmConnections

            store = CrmConnections
        super().__init__(connection_id, oauth, store)
