"""How a ticket is applied. Adapters do not choose "new ticket" versus "note".

- ``OpenOrNoteStrategy``: form submissions. One open ticket per requester.
- ``SessionTicketStrategy``: the support-ticket skill. One ticket per chat,
  written by the AI, created Open or Closed.

Both record the ticket against the chat, so a form ticket and the
conversation ticket from the same chat end up as one ticket.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional, Protocol

from helpdesk.contracts import HelpdeskProvider, SupportRequest, TicketDraft, TicketStatus
from helpdesk.formatting import ticket_body, ticket_subject
from integrations.common.contact_fields import looks_like_email


class TicketLedger(Protocol):
    """Where the last ticket per requester and connection is remembered."""

    def last_ticket(self, connection_id: str, email: str) -> Optional[str]: ...

    def remember(self, bot_id: str, connection_id: str, email: str, ticket_id: str) -> None: ...

    def touch(self, connection_id: str, email: str) -> None: ...


class SessionLedger(Protocol):
    """Which ticket a chat already has on a connection."""

    def ticket_for(self, connection_id: str, session_id: str) -> Optional[str]: ...

    def remember(self, bot_id: str, connection_id: str, session_id: str, ticket_id: str) -> None: ...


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

    def __init__(self, ledger: TicketLedger, sessions: Optional[SessionLedger] = None):
        self._ledger = ledger
        self._sessions = sessions

    async def sync(self, provider: HelpdeskProvider, request: SupportRequest, *, bot_id: str, connection_id: str) -> str:
        email = (request.email or "").strip()
        if not looks_like_email(email):
            return ""
        body = ticket_body(request)
        known = self._ledger.last_ticket(connection_id, email)
        ticket_id = ""
        if known:
            existing = await provider.open_ticket(known)
            if existing is not None:
                await provider.add_note(existing, body)
                self._ledger.touch(connection_id, email)
                ticket_id = existing.id
        if not ticket_id:
            ticket_id = await provider.create_ticket(request, ticket_subject(request), body)
            self._ledger.remember(bot_id, connection_id, email, ticket_id)
        if self._sessions is not None:
            self._sessions.remember(bot_id, connection_id, request.session_id, ticket_id)
        return ticket_id


class SessionTicketStrategy(TicketSyncStrategy):
    """One ticket per chat, from an AI-written ``TicketDraft``.

    When the chat already has an open ticket on this connection (a form
    opened it), the draft is added to it as a private note and the ticket
    is moved to the draft's status. Otherwise a ticket is created in that
    status. An open ticket is also remembered for the requester, so a later
    form submission notes onto it.
    """

    NOTE_HEADING = "Conversation summary from Emly:"

    def __init__(self, draft: TicketDraft, sessions: SessionLedger, requesters: Optional[TicketLedger] = None):
        self._draft = draft
        self._sessions = sessions
        self._requesters = requesters

    async def sync(self, provider: HelpdeskProvider, request: SupportRequest, *, bot_id: str, connection_id: str) -> str:
        email = (request.email or "").strip()
        if not looks_like_email(email):
            return ""
        draft = self._draft
        known = self._sessions.ticket_for(connection_id, request.session_id)
        if known:
            existing = await provider.open_ticket(known)
            if existing is not None:
                await provider.add_note(existing, f"{self.NOTE_HEADING}\n\n{draft.body}")
                if draft.status is not TicketStatus.OPEN:
                    await provider.set_status(existing, draft.status)
                return existing.id
        ticket_id = await provider.create_ticket(request, draft.subject, draft.body, draft.status, draft.priority)
        self._sessions.remember(bot_id, connection_id, request.session_id, ticket_id)
        if self._requesters is not None and draft.status is TicketStatus.OPEN:
            self._requesters.remember(bot_id, connection_id, email, ticket_id)
        return ticket_id
