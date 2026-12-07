"""The shared token proxy, bound to helpdesk connections and ``HelpdeskAuthError``."""
from __future__ import annotations

from helpdesk.contracts import HelpdeskAuthError
from integrations.common import token_proxy as _shared


class HelpdeskTokenProxy(_shared.RefreshingTokenProxy):
    auth_error = HelpdeskAuthError


class HelpdeskTokenSource(_shared.ConnectionTokenSource):
    """One ``helpdesk_connection`` row and the Zoho Desk OAuth client."""

    auth_error = HelpdeskAuthError
    gone_message = "helpdesk connection is gone"
    unreadable_message = "stored helpdesk token cannot be read"
    incomplete_message = "helpdesk credentials are incomplete"
    invalid_grant_message = (
        "Zoho no longer accepts this connection (invalid_grant). Click Connect to sign in again."
    )

    def __init__(self, connection_id: str, oauth, store=None):
        if store is None:
            from models.helpdesk_connections import HelpdeskConnections

            store = HelpdeskConnections
        super().__init__(connection_id, oauth, store)
