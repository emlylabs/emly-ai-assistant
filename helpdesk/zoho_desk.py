"""Zoho Desk tickets over the REST API (``/api/v1``).

Auth is a Zoho OAuth token for the connection; every call names the
organization in the ``orgId`` header. A ticket needs a department and a
contact, and the contact is created inline from the requester's email.
https://desk.zoho.com/DeskAPIDocument#Tickets
"""
from __future__ import annotations

import logging
from typing import Optional

from helpdesk.base import BaseHelpdeskAdapter
from helpdesk.contracts import (
    ConnectionVerifier,
    ExistingTicket,
    HelpdeskError,
    HelpdeskProvider,
    SupportRequest,
    TicketPriority,
    TicketStatus,
    require_ticket_id,
)
from helpdesk.formatting import as_html
from helpdesk.providers import TICKET_TAG, ZOHO_DESK, allow_zoho_desk_origin
from integrations.common.http import read_json
from integrations.common.text import split_name

log = logging.getLogger(__name__)

_STATUS = {TicketStatus.OPEN: "Open", TicketStatus.CLOSED: "Closed"}
# Zoho Desk ships with High / Medium / Low.
_PRIORITY = {
    TicketPriority.LOW: "Low",
    TicketPriority.NORMAL: "Medium",
    TicketPriority.HIGH: "High",
    TicketPriority.URGENT: "High",
}


def _zoho_desk_id(value: object, what: str) -> str:
    text = str(value if value is not None else "").strip()
    if not text.isdigit() or len(text) > 32:
        raise HelpdeskError(f"zoho_desk {what} is not set")
    return text


class ZohoDeskDirectory(BaseHelpdeskAdapter, ConnectionVerifier):
    """Organizations and departments, for the admin's picker. Needs no ``orgId`` for organizations."""

    provider_id = ZOHO_DESK

    def __init__(self, auth, desk_origin: str, org_id: Optional[str] = None, client_factory=None):
        headers = {"orgId": _zoho_desk_id(org_id, "organization")} if org_id else None
        super().__init__(auth, f"{allow_zoho_desk_origin(desk_origin)}/api/v1", client_factory, headers)

    async def organizations(self) -> list[dict]:
        response = await self._request("GET", "/organizations")
        rows = read_json(response).get("data") or []
        return [
            {"id": str(row.get("id")), "name": str(row.get("companyName") or row.get("portalName") or row.get("id"))}
            for row in rows
            if isinstance(row, dict) and str(row.get("id") or "").isdigit()
        ]

    async def departments(self) -> list[dict]:
        if "orgId" not in self._extra:
            raise HelpdeskError("zoho_desk organization is not set")
        response = await self._request("GET", "/departments", params={"isEnabled": "true", "limit": 100})
        rows = read_json(response).get("data") or []
        return [
            {"id": str(row.get("id")), "name": str(row.get("name") or row.get("id"))}
            for row in rows
            if isinstance(row, dict) and str(row.get("id") or "").isdigit()
        ]

    async def verify(self) -> None:
        await self._request("GET", "/organizations")


class ZohoDeskAdapter(BaseHelpdeskAdapter, HelpdeskProvider, ConnectionVerifier):
    provider_id = ZOHO_DESK

    def __init__(self, auth, desk_origin: str, org_id: str, department_id: str, client_factory=None):
        super().__init__(
            auth,
            f"{allow_zoho_desk_origin(desk_origin)}/api/v1",
            client_factory,
            {"orgId": _zoho_desk_id(org_id, "organization")},
        )
        self._department_id = _zoho_desk_id(department_id, "department")

    async def open_ticket(self, ticket_id: str) -> Optional[ExistingTicket]:
        ticket_id = require_ticket_id(ticket_id)
        response = await self._call("GET", f"/tickets/{ticket_id}")
        if response.status_code in (404, 422):
            return None
        self._raise_for_status(response)
        ticket = read_json(response)
        if ticket.get("isDeleted") or ticket.get("isSpam"):
            return None
        if str(ticket.get("statusType") or "").lower() == "closed":
            return None
        return ExistingTicket(id=ticket_id, status=str(ticket.get("status") or ""))

    async def create_ticket(
        self,
        request: SupportRequest,
        subject: str,
        body: str,
        status: TicketStatus = TicketStatus.OPEN,
        priority: TicketPriority | None = None,
    ) -> str:
        first, last = split_name(request.name, request.email)
        contact = {"email": request.email[:100], "lastName": last}
        if first:
            contact["firstName"] = first
        if request.phone:
            contact["phone"] = request.phone[:50]
        payload = {
            "subject": subject,
            "departmentId": self._department_id,
            "contact": contact,
            "description": as_html(body),
            "email": request.email[:100],
        }
        if request.phone:
            payload["phone"] = request.phone[:50]
        if status is not TicketStatus.OPEN:
            payload["status"] = _STATUS[status]
        if priority is not None:
            payload["priority"] = _PRIORITY[priority]
        response = await self._request("POST", "/tickets", json_body=payload)
        ticket_id = require_ticket_id(read_json(response).get("id"))
        await self._tag(ticket_id)
        return ticket_id

    async def _tag(self, ticket_id: str) -> None:
        # Tagging is a convenience for agents. The ticket already exists, so a
        # failure here is logged, not raised (raising would open a duplicate
        # on the next submission).
        try:
            await self._request("POST", f"/tickets/{ticket_id}/associateTag", json_body={"tags": [TICKET_TAG]})
        except Exception:
            log.warning("zoho desk ticket created but could not be tagged ticket=%s", ticket_id)

    async def add_note(self, ticket: ExistingTicket, body: str) -> None:
        ticket_id = require_ticket_id(ticket.id)
        await self._request(
            "POST",
            f"/tickets/{ticket_id}/comments",
            json_body={"isPublic": False, "contentType": "plainText", "content": body},
        )

    async def set_status(self, ticket: ExistingTicket, status: TicketStatus) -> None:
        ticket_id = require_ticket_id(ticket.id)
        await self._request("PATCH", f"/tickets/{ticket_id}", json_body={"status": _STATUS[status]})

    async def verify(self) -> None:
        await self._request("GET", "/departments", params={"limit": 1})
