"""Zendesk Support tickets over the REST API (``/api/v2``).

Auth is an agent's API token (``{email}/token`` Basic). Tickets are created
with an inline requester, so Zendesk finds or creates the end user by email.
https://developer.zendesk.com/api-reference/ticketing/tickets/tickets/
"""
from __future__ import annotations

from typing import Any, Optional

from helpdesk.base import BaseHelpdeskAdapter
from helpdesk.contracts import (
    ConnectionVerifier,
    ExistingTicket,
    HelpdeskAuthError,
    HelpdeskError,
    HelpdeskProvider,
    SupportRequest,
    TicketPriority,
    TicketStatus,
    require_ticket_id,
)
from helpdesk.providers import TICKET_TAG, ZENDESK, zendesk_origin
from integrations.common.http import read_json

_CLOSED = {"solved", "closed", "deleted"}
_AGENT_ROLES = {"agent", "admin"}
# Zendesk's "closed" is reached from "solved" automatically and can't be set.
_STATUS = {TicketStatus.OPEN: "open", TicketStatus.CLOSED: "solved"}
_PRIORITY = {
    TicketPriority.LOW: "low",
    TicketPriority.NORMAL: "normal",
    TicketPriority.HIGH: "high",
    TicketPriority.URGENT: "urgent",
}


class ZendeskAdapter(BaseHelpdeskAdapter, HelpdeskProvider, ConnectionVerifier):
    provider_id = ZENDESK

    def __init__(self, auth, subdomain: str, client_factory=None):
        super().__init__(auth, f"{zendesk_origin(subdomain)}/api/v2", client_factory)
        self._me: dict | None = None

    async def _current_user(self) -> dict:
        if self._me is None:
            response = await self._request("GET", "/users/me.json")
            self._me = read_json(response).get("user") or {}
        return self._me

    async def _assignee_id(self) -> int:
        """The API agent. Zendesk refuses to solve a ticket nobody is assigned to."""
        user_id = (await self._current_user()).get("id")
        if not isinstance(user_id, int):
            raise HelpdeskAuthError("zendesk did not accept the email and API token")
        return user_id

    def error_code(self, payload: Any) -> str:
        # {"error": "RecordInvalid", "description": ...} or {"error": {"title": ..., "message": ...}}
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                title = error.get("title") or error.get("message")
                if isinstance(title, str) and title.strip():
                    return title.strip()[:200]
        return super().error_code(payload)

    async def open_ticket(self, ticket_id: str) -> Optional[ExistingTicket]:
        ticket_id = require_ticket_id(ticket_id)
        response = await self._call("GET", f"/tickets/{ticket_id}.json")
        if response.status_code == 404:
            return None
        self._raise_for_status(response)
        ticket = read_json(response).get("ticket") or {}
        status = str(ticket.get("status") or "").lower()
        if status in _CLOSED:
            return None
        return ExistingTicket(id=ticket_id, status=status)

    async def create_ticket(
        self,
        request: SupportRequest,
        subject: str,
        body: str,
        status: TicketStatus = TicketStatus.OPEN,
        priority: TicketPriority | None = None,
    ) -> str:
        requester = {"email": request.email[:254]}
        requester["name"] = (request.name or request.email.split("@", 1)[0])[:255]
        ticket = {
            "subject": subject,
            "comment": {"body": body},
            "requester": requester,
            "tags": [TICKET_TAG],
        }
        if status is TicketStatus.CLOSED:
            ticket["status"] = _STATUS[status]
            ticket["assignee_id"] = await self._assignee_id()
        if priority is not None:
            ticket["priority"] = _PRIORITY[priority]
        response = await self._request("POST", "/tickets.json", json_body={"ticket": ticket})
        ticket = read_json(response).get("ticket") or {}
        return require_ticket_id(ticket.get("id"))

    async def add_note(self, ticket: ExistingTicket, body: str) -> None:
        ticket_id = require_ticket_id(ticket.id)
        await self._request(
            "PUT",
            f"/tickets/{ticket_id}.json",
            json_body={"ticket": {"comment": {"body": body, "public": False}}},
        )

    async def set_status(self, ticket: ExistingTicket, status: TicketStatus) -> None:
        ticket_id = require_ticket_id(ticket.id)
        fields: dict = {"status": _STATUS[status]}
        if status is TicketStatus.CLOSED:
            current = await self._request("GET", f"/tickets/{ticket_id}.json")
            if not (read_json(current).get("ticket") or {}).get("assignee_id"):
                fields["assignee_id"] = await self._assignee_id()
        await self._request("PUT", f"/tickets/{ticket_id}.json", json_body={"ticket": fields})

    async def verify(self) -> None:
        self._me = None
        user = await self._current_user()
        # Wrong credentials can still answer 200 with the anonymous user.
        if user.get("id") in (None, ""):
            raise HelpdeskAuthError("zendesk did not accept the email and API token")
        if str(user.get("role") or "").lower() not in _AGENT_ROLES:
            raise HelpdeskError("zendesk the API token belongs to an end user, not an agent")
