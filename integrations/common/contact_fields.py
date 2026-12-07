"""Pull contact details out of a widget submission or chat slots.

Shared by CRM lead capture and helpdesk ticket capture so both read a
visitor's email, name and phone the same way.
"""
from __future__ import annotations

import json
from typing import Any

EMAIL_KEYS = ("email", "email_address", "work_email")
NAME_KEYS = ("full_name", "name")
PHONE_KEYS = ("phone", "phone_number", "mobile")
MESSAGE_KEYS = ("use_case", "message", "notes", "requirement", "details")
# A stored visitor profile fills gaps only when this submission itself
# collected something. A button click must not open a record.
CONTACT_KEYS = EMAIL_KEYS + NAME_KEYS + PHONE_KEYS + ("first_name", "last_name", "use_case")


def looks_like_email(value: str) -> bool:
    if not value or len(value) > 320 or any(ch.isspace() for ch in value):
        return False
    local, sep, domain = value.partition("@")
    return bool(sep and local and domain and "." in domain and "@" not in domain)


def text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def as_dict(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def first(sources: list, keys: tuple) -> str:
    for source in sources:
        for key in keys:
            found = text(source.get(key))
            if found:
                return found
    return ""


def any_email(source: dict) -> str:
    for value in source.values():
        found = text(value)
        if looks_like_email(found):
            return found
    return ""


def has_contact_field(sources: list) -> bool:
    for source in sources:
        for key in CONTACT_KEYS:
            if text(source.get(key)):
                return True
    return False


def widget_contact(payload: dict, user: Any = None) -> tuple[str, str, str, dict]:
    """``(email, name, phone, action)`` from a widget submission.

    The email has to be on this submission; a stored visitor profile only
    fills gaps when the form collected some contact field. ``action`` is
    the decoded ``action_payload``. ``email`` is "" when none was found.
    """
    action = as_dict(payload.get("action_payload"))
    sources = [action, payload]
    email = first(sources, EMAIL_KEYS)
    if not looks_like_email(email):
        # The form builder lets an admin key an email field anything
        # (``field``, ``contact``...). Take the first submitted value that
        # is an email, as chat slots do.
        email = any_email(action) or email
    if not looks_like_email(email) and user is not None and has_contact_field(sources):
        email = text(getattr(user, "email", None))
    if not looks_like_email(email):
        return "", "", "", action
    name = first(sources, NAME_KEYS)
    if not name:
        first_name = text(action.get("first_name")) or text(payload.get("first_name"))
        last_name = text(action.get("last_name")) or text(payload.get("last_name"))
        if not first_name and not last_name and user is not None:
            # The form did not ask for a name. Use the visitor profile.
            first_name = text(getattr(user, "first_name", None))
            last_name = text(getattr(user, "last_name", None))
        name = " ".join(part for part in (first_name, last_name) if part)
    phone = first(sources, PHONE_KEYS)
    if not phone and user is not None:
        phone = text(getattr(user, "phone", None))
    return email, name, phone, action
