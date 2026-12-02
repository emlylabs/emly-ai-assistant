"""Freshdesk tickets over the REST API (``/api/v2``).

Auth is an agent's API key (Basic, password ``X``). Tickets are created
with the requester's email, so Freshdesk finds or creates the contact.
https://developers.freshdesk.com/api/#tickets
"""
from __future__ import annotations

from typing import Any, Optional

from helpdesk.base import BaseHelpdeskAdapter
from helpdesk.contracts import (
    ConnectionVerifier,
    ExistingTicket,
    HelpdeskProvider,
    SupportRequest,
    TicketPriority,
    TicketStatus,
    require_ticket_id,
)
from helpdesk.formatting import as_html
from helpdesk.providers import FRESHDESK, TICKET_TAG, freshdesk_origin
from integrations.common.http import read_json

# Ticket status: 2 Open, 3 Pending, 4 Resolved, 5 Closed. Custom statuses are > 5 and count as open.
STATUS_OPEN = 2
STATUS_CLOSED = 5
_DONE = {4, 5}
_STATUS = {TicketStatus.OPEN: STATUS_OPEN, TicketStatus.CLOSED: STATUS_CLOSED}
PRIORITY_LOW = 1
_PRIORITY = {TicketPriority.LOW: 1, TicketPriority.NORMAL: 2, TicketPriority.HIGH: 3, TicketPriority.URGENT: 4}
SOURCE_CHAT = 7


class FreshdeskAdapter(BaseHelpdeskAdapter, HelpdeskProvider, ConnectionVerifier):
    provider_id = FRESHDESK

    def __init__(self, auth, subdomain: str, client_factory=None):
        super().__init__(auth, f"{freshdesk_origin(subdomain)}/api/v2", client_factory)

    def error_code(self, payload: Any) -> str:
        # {"description": "Validation failed", "errors": [{"field": ..., "code": ...}]}
        if isinstance(payload, dict):
            errors = payload.get("errors")
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                first = errors[0]
                parts = [str(first.get(k)) for k in ("field", "code") if first.get(k)]
                if parts:
                    return " ".join(parts)[:200]
        return super().error_code(payload)

    async def open_ticket(self, ticket_id: str) -> Optional[ExistingTicket]:
        ticket_id = require_ticket_id(ticket_id)
        response = await self._call("GET", f"/tickets/{ticket_id}")
        if response.status_code == 404:
            return None
        self._raise_for_status(response)
        ticket = read_json(response)
        if ticket.get("deleted") or ticket.get("spam"):
            return None
        try:
            status = int(ticket.get("status"))
        except (TypeError, ValueError):
            return None
        if status in _DONE:
            return None
        return ExistingTicket(id=ticket_id, status=str(status))

    async def create_ticket(
        self,
        request: SupportRequest,
        subject: str,
        body: str,
        status: TicketStatus = TicketStatus.OPEN,
        priority: TicketPriority | None = None,
    ) -> str:
        payload = {
            "email": request.email[:254],
            "subject": subject,
            "description": as_html(body),
            "status": _STATUS[status],
            "priority": _PRIORITY[priority] if priority is not None else PRIORITY_LOW,
            "source": SOURCE_CHAT,
            "tags": [TICKET_TAG],
        }
        if request.name:
            payload["name"] = request.name[:255]
        response = await self._request("POST", "/tickets", json_body=payload)
        return require_ticket_id(read_json(response).get("id"))

    async def add_note(self, ticket: ExistingTicket, body: str) -> None:
        ticket_id = require_ticket_id(ticket.id)
        await self._request(
            "POST",
            f"/tickets/{ticket_id}/notes",
            json_body={"body": as_html(body), "private": True},
        )

    async def set_status(self, ticket: ExistingTicket, status: TicketStatus) -> None:
        ticket_id = require_ticket_id(ticket.id)
        await self._request("PUT", f"/tickets/{ticket_id}", json_body={"status": _STATUS[status]})

    async def verify(self) -> None:
        await self._request("GET", "/agents/me")
