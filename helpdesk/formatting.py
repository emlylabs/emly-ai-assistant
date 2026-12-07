"""The words a ticket carries. The same text goes to every helpdesk."""
from __future__ import annotations

import html

from helpdesk.contracts import SupportRequest
SUBJECT_LIMIT = 150
BODY_LIMIT = 30000
TRANSCRIPT_TURNS = 20
_TURN_LIMIT = 2000


def _title(form_title: str) -> str:
    text = (form_title or "").strip().replace("_", " ")
    return text[:1].upper() + text[1:] if text else "Website chat"


def ticket_subject(request: SupportRequest) -> str:
    who = request.name or request.email
    return f"{_title(request.form_title)}: {who}"[:SUBJECT_LIMIT]


def ticket_body(request: SupportRequest) -> str:
    """Plain text: who, what they submitted, a link back, and the recent conversation."""
    when = request.captured_at.strftime("%Y-%m-%d %H:%M UTC")
    lines = [f'Submitted {when} through the "{_title(request.form_title)}" form.', ""]
    if request.name:
        lines.append(f"Name: {request.name}")
    lines.append(f"Email: {request.email}")
    if request.phone:
        lines.append(f"Phone: {request.phone}")
    if request.message:
        lines += ["", "Message:", request.message]
    if request.form_fields:
        lines += ["", "Form fields:"]
        lines += [f"- {label}: {value}" for label, value in request.form_fields]
    if request.conversation_url:
        lines += ["", f"Conversation in Emly: {request.conversation_url}"]
    turns = request.transcript[-TRANSCRIPT_TURNS:]
    if turns:
        lines += ["", f"Recent conversation (last {len(turns)} messages):"]
        lines += transcript_lines(turns)
    # Keep the head: who and what they asked matter more than the oldest turns.
    return "\n".join(lines)[:BODY_LIMIT]


def transcript_lines(turns) -> list[str]:
    """``Visitor: …`` / ``Assistant: …`` lines, each capped."""
    out = []
    for role, text in turns:
        speaker = "Visitor" if role == "user" else "Assistant"
        out.append(f"{speaker}: {(text or '').strip()[:_TURN_LIMIT]}")
    return out


def as_html(text: str) -> str:
    """Escaped text with line breaks, for helpdesks whose ticket body is HTML."""
    return html.escape(text or "").replace("\n", "<br>")
