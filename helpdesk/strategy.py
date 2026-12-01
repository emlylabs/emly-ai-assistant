"""How a support request is applied. Adapters do not choose "new ticket" versus "note"."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional, Protocol

from helpdesk.contracts import HelpdeskProvider, SupportRequest
from helpdesk.formatting import ticket_body, ticket_subject
from integrations.common.contact_fields import looks_like_email


class TicketLedger(Protocol):
    """Where the last ticket per requester and connection is remembered."""

    def last_ticket(self, connection_id: str, email: str) -> Optional[str]: ...

    def remember(self, bot_id: str, connection_id: str, email: str, ticket_id: str) -> None: ...

    def touch(self, connection_id: str, email: str) -> None: ...


class TicketSyncStrategy(ABC):
    @abstractmethod
    async def sync(self, provider: HelpdeskProvider, request: SupportRequest, *, bot_id: str, connection_id: str) -> str:
        """Send ``request`` through ``provider``. Return the ticket id it landed on."""


class OpenOrNoteStrategy(TicketSyncStrategy):
    """One open ticket per requester per helpdesk.

    If Emly already opened a ticket for this email on this connection and
    the helpdesk still has it open, the request becomes a private note on
    it. Otherwise a new ticket is opened and remembered.

    The ledger is local rather than a helpdesk search: vendor search
    indexes lag by minutes, which would open duplicates for quick resubmits.
    """

    def __init__(self, ledger: TicketLedger):
        self._ledger = ledger

    async def sync(self, provider: HelpdeskProvider, request: SupportRequest, *, bot_id: str, connection_id: str) -> str:
        email = (request.email or "").strip()
        if not looks_like_email(email):
            return ""
        body = ticket_body(request)
        known = self._ledger.last_ticket(connection_id, email)
        if known:
            existing = await provider.open_ticket(known)
            if existing is not None:
                await provider.add_note(existing, body)
                self._ledger.touch(connection_id, email)
                return existing.id
        ticket_id = await provider.create_ticket(request, ticket_subject(request), body)
        self._ledger.remember(bot_id, connection_id, email, ticket_id)
        return ticket_id
