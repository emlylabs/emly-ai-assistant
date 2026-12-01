"""Build a ``CapturedLead`` from a widget submission or filled chat slots."""
from __future__ import annotations

from typing import Any, Optional

from crm.contracts import CapturedLead
from integrations.common.contact_fields import (
    EMAIL_KEYS,
    MESSAGE_KEYS,
    NAME_KEYS,
    PHONE_KEYS,
    first,
    looks_like_email,
    text,
    widget_contact,
)

__all__ = ["lead_from_slots", "lead_from_widget", "looks_like_email"]


def lead_from_slots(slots: Any, source: str) -> Optional[CapturedLead]:
    """A finished slot form. No usable email means there is nothing to match on."""
    if not isinstance(slots, dict):
        return None
    email = first([slots], EMAIL_KEYS)
    if not looks_like_email(email):
        for value in slots.values():
            candidate = text(value)
            if looks_like_email(candidate):
                email = candidate
                break
    if not looks_like_email(email):
        return None
    name = first([slots], NAME_KEYS)
    if not name:
        name = " ".join(
            part for part in (text(slots.get("first_name")), text(slots.get("last_name"))) if part
        )
    return CapturedLead(
        email=email,
        name=name,
        phone=first([slots], PHONE_KEYS),
        use_case=first([slots], MESSAGE_KEYS),
        source=source,
    )


def lead_from_widget(payload: Any, user: Any = None) -> Optional[CapturedLead]:
    """A stored widget action. The email has to be on this submission."""
    if not isinstance(payload, dict):
        return None
    email, name, phone, action = widget_contact(payload, user)
    if not email:
        return None
    title = text(payload.get("form_title")) or "widget"
    return CapturedLead(
        email=email,
        name=name,
        phone=phone,
        use_case=first([action, payload], MESSAGE_KEYS),
        source=f"widget:{title}"[:80],
    )
