"""The capture text both CRMs store, and the name split Zoho requires."""
from __future__ import annotations

from crm.contracts import CapturedLead
from integrations.common.text import clip_details, split_name

__all__ = ["clip_details", "format_capture", "split_name"]


def format_capture(lead: CapturedLead) -> str:
    """One block of text: when, who, and why. The same words go to both CRMs."""
    when = lead.captured_at.strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"Captured {when}"]
    if lead.name:
        lines.append(f"Name: {lead.name}")
    lines.append(f"Email: {lead.email}")
    if lead.phone:
        lines.append(f"Phone: {lead.phone}")
    if lead.use_case:
        lines.append(f"Use case: {lead.use_case}")
    if lead.source:
        lines.append(f"Source: {lead.source}")
    return "\n".join(lines)
