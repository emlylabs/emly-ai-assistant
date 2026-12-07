"""The helpdesk surface the rest of the app programs against.

Adapters speak one vendor's HTTP. They do not decide whether a submission
opens a ticket or adds to one; ``OpenOrNoteStrategy`` does that.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional

from integrations.common.errors import IntegrationAuthError, IntegrationError


class HelpdeskError(IntegrationError):
    """A helpdesk call failed. The message is safe to store and show to an admin."""


class HelpdeskAuthError(HelpdeskError, IntegrationAuthError):
    """Credentials were refused or a token could not be refreshed. No secret in the message."""


class TicketStatus(str, Enum):
    """Where a ticket starts. Each adapter maps it to its vendor's value."""

    OPEN = "open"
    CLOSED = "closed"  # the customer's issue was solved in the chat


class TicketPriority(str, Enum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"

    @classmethod
    def parse(cls, value: object) -> "TicketPriority":
        text = str(value or "").strip().lower()
        aliases = {"medium": cls.NORMAL, "normal": cls.NORMAL, "low": cls.LOW, "high": cls.HIGH, "urgent": cls.URGENT}
        return aliases.get(text, cls.NORMAL)


@dataclass(frozen=True)
class SupportRequest:
    """One visitor's request for help. ``email`` identifies the requester."""

    email: str
    name: str = ""
    phone: str = ""
    message: str = ""
    form_title: str = ""
    form_fields: tuple = ()  # ((label, value), ...) in submission order
    session_id: str = ""
    conversation_url: str = ""
    transcript: tuple = ()  # ((role, text), ...) oldest first
    captured_at: datetime = field(default_factory=datetime.utcnow)


@dataclass(frozen=True)
class TicketDraft:
    """A ticket written from a conversation: what to file and in which state."""

    subject: str
    body: str
    status: TicketStatus = TicketStatus.OPEN
    priority: Optional[TicketPriority] = None


@dataclass(frozen=True)
class ExistingTicket:
    """A ticket the helpdesk still has open."""

    id: str
    status: str = ""


class HelpdeskProvider(ABC):
    """One vendor's ticket API. Built per connection, used for a single sync."""

    @abstractmethod
    async def open_ticket(self, ticket_id: str) -> Optional[ExistingTicket]:
        """The ticket when it still exists and is not solved or closed, else ``None``."""

    @abstractmethod
    async def create_ticket(
        self,
        request: SupportRequest,
        subject: str,
        body: str,
        status: TicketStatus = TicketStatus.OPEN,
        priority: Optional[TicketPriority] = None,
    ) -> str:
        """Create a ticket for the requester in ``status`` and return its id."""

    @abstractmethod
    async def add_note(self, ticket: ExistingTicket, body: str) -> None:
        """Add ``body`` to the ticket as a private (agent-only) note."""

    @abstractmethod
    async def set_status(self, ticket: ExistingTicket, status: TicketStatus) -> None:
        """Move an existing ticket to ``status``."""


class ConnectionVerifier(ABC):
    """Checks that stored credentials work. Only the admin save and test paths use it."""

    @abstractmethod
    async def verify(self) -> None:
        """Return quietly when the credentials work. Raise ``HelpdeskAuthError`` otherwise."""


def require_ticket_id(value: object) -> str:
    """A ticket id we are about to put in a URL path.

    Digits only, so a value from a response cannot change the host or the path.
    """
    text = str(value if value is not None else "").strip()
    if not text.isdigit() or len(text) > 32:
        raise HelpdeskError("unexpected ticket id")
    return text
