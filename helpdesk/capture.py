"""Build a ``SupportRequest`` from a stored widget form submission."""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

from helpdesk.contracts import SupportRequest
from integrations.common.contact_fields import MESSAGE_KEYS, first, text, widget_contact

log = logging.getLogger(__name__)

# Keys the widget adds to a submission that are not answers from the visitor.
_INTERNAL_KEYS = frozenset({
    "form_title", "form_id", "action_name", "action_value", "session_id", "message_id",
    "page", "page_url", "files", "attachments",
})
_FIELD_LIMIT = 40
_VALUE_LIMIT = 1000
TRANSCRIPT_LIMIT = 20
# Form triggers the bot emits for the widget. Never part of what a person reads.
_INTERNAL_CODE = re.compile(r"<internal_code>.*?(?:</internal_code>|$)", re.IGNORECASE | re.DOTALL)


def clean_message(text: str) -> str:
    """Message text as a person reads it: no ``<internal_code>`` form triggers."""
    return _INTERNAL_CODE.sub("", text or "").strip()


def _label(key: str) -> str:
    words = str(key).replace("_", " ").strip()
    return (words[:1].upper() + words[1:])[:80] if words else ""


def _value(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(v for v in (text(item) for item in value) if v)[:_VALUE_LIMIT]
    return text(value)[:_VALUE_LIMIT]


def form_fields(action: dict) -> tuple:
    """``((label, value), ...)`` for what the visitor filled in, in submission order."""
    rows = []
    for key, value in action.items():
        if not isinstance(key, str) or key in _INTERNAL_KEYS:
            continue
        shown = _value(value)
        label = _label(key)
        if shown and label:
            rows.append((label, shown))
        if len(rows) >= _FIELD_LIMIT:
            break
    return tuple(rows)


def recent_transcript(
    bot_id: str, user_id: Optional[str], session_id: Optional[str], limit: int = TRANSCRIPT_LIMIT
) -> tuple:
    """``((role, text), ...)``, oldest first, at most ``limit`` turns.

    Form submissions and ``<internal_code>`` triggers are left out. Empty on any error.
    """
    if not (bot_id and user_id and session_id):
        return ()
    try:
        from models.emly_messages import EMLYMessages, is_form_submission

        messages = EMLYMessages.get_messages_v2(bot_id=bot_id, user_id=user_id, session_id=session_id)
    except Exception:
        log.exception("helpdesk transcript could not be loaded bot=%s", bot_id)
        return ()
    turns = []
    for message in messages:  # newest first
        if is_form_submission(getattr(message, "expanded_query", None)):
            continue
        body = clean_message(getattr(message, "message", "") or "")
        if body:
            turns.append(((getattr(message, "role", "") or "").lower(), body))
        if len(turns) >= limit:
            break
    return tuple(reversed(turns))


def conversation_url(bot_id: str, session_id: Optional[str]) -> str:
    if not session_id:
        return ""
    try:
        from services.widget_email import build_conversation_url

        return build_conversation_url(bot_id, session_id)
    except Exception:
        log.exception("helpdesk conversation link could not be built bot=%s", bot_id)
        return ""


def request_from_widget(bot_id: str, payload: Any, user: Any = None) -> Optional[SupportRequest]:
    """A stored widget form. ``None`` when it carries no usable requester email."""
    if not isinstance(payload, dict):
        return None
    email, name, phone, action = widget_contact(payload, user)
    if not email:
        return None
    session_id = text(payload.get("session_id"))
    return SupportRequest(
        email=email,
        name=name,
        phone=phone,
        message=first([action, payload], MESSAGE_KEYS),
        form_title=text(payload.get("form_title"))[:120],
        form_fields=form_fields(action),
        session_id=session_id,
        conversation_url=conversation_url(bot_id, session_id),
        transcript=recent_transcript(bot_id, getattr(user, "id", None), session_id),
    )
