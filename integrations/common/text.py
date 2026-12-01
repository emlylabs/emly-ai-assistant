"""Text helpers shared by CRM and helpdesk payload builders."""
from __future__ import annotations

DETAIL_LIMIT = 30000


def clip_details(text: str, limit: int = DETAIL_LIMIT) -> str:
    """Keep the newest part of a description that would otherwise be huge."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[-limit:]


def split_name(name: str, email: str) -> tuple[str, str]:
    """``(first, last)``. A single word is the last name.

    Several vendors require a last name. With no name at all, the mailbox of
    the email stands in, so the create call still has the required field.
    """
    parts = [part for part in (name or "").split() if part]
    if len(parts) >= 2:
        return parts[0][:40], " ".join(parts[1:])[:80]
    if len(parts) == 1:
        return "", parts[0][:80]
    local = (email.split("@", 1)[0] if email else "").strip() or "Lead"
    return "", local[:80]
