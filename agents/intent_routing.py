"""Keep a contact-collection topic from starting on an unrelated question.

A sales bot's lead form asks "Could you share your full name?" as soon as
that topic is selected. An out-of-scope question ("do you sell air
conditioners?") must be answered, or declined with an offer to involve the
sales team, and must not open the form. The form starts only when the
visitor asks for a quote, a callback, or to be contacted.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional, Sequence

OUT_OF_SCOPE_REPLY = (
    "That's outside what I can help with here. I cover the products and plans "
    "this assistant is set up for. If you'd like a quote or a callback, just "
    "say so and I'll take your details for the sales team."
)

_CONTACT_REQUEST = re.compile(
    r"\b("
    r"quotes?|callbacks?|call\s+me|"
    r"contact(?:\s+me|\s+us)?|"
    r"get\s+in\s+touch|reach\s+out|"
    r"book\s+a\s+(?:demo|call|meeting)|"
    r"talk\s+to\s+(?:sales|someone|a\s+(?:person|human|rep))|"
    r"speak\s+(?:to|with)\s+(?:sales|someone|a\s+(?:person|human|rep))|"
    r"connect\s+me|sign\s+me\s+up|"
    r"my\s+(?:name|email|number)\s+is|"
    r"here(?:'s| is)\s+my\s+(?:name|email|number)"
    r")\b",
    re.IGNORECASE,
)


def wants_to_be_contacted(text: str) -> bool:
    return bool(_CONTACT_REQUEST.search(text or ""))


def collects_contact_details(topic: Any) -> bool:
    """A topic that will ask for required details before it answers."""
    if topic is None or getattr(topic, "skip_slot_filling", False):
        return False
    return any(getattr(slot, "required", False) for slot in (getattr(topic, "slots", None) or []))


def prefer_answer_topic(
    chosen: str,
    user_input: str,
    topics: Mapping[str, Any],
    available: Sequence[str],
) -> str:
    """Return ``chosen`` unless it would open a contact form the visitor didn't ask for.

    Then return the first available topic that answers instead of collecting
    details. If every topic collects details, ``chosen`` is unchanged and the
    topic agent declines to open the form. A support-ticket skill only opens
    on an explicit ticket request here; accepting the bot's ticket offer is
    routed before the router runs (``ticket_consent``).
    """
    cfg = topics.get(chosen) if topics else None
    if cfg is None or not collects_contact_details(cfg):
        return chosen
    asked = wants_ticket(user_input) if is_ticket_topic(cfg) else wants_to_be_contacted(user_input)
    if asked:
        return chosen
    for name in available:
        other = topics.get(name)
        if other is not None and not collects_contact_details(other):
            return name
    return chosen


# ---------------------------------------------------------------------------
# Support-ticket skill: the bot offers a ticket, the visitor accepts.
# ---------------------------------------------------------------------------

DEFAULT_TICKET_OFFER = "Would you like me to create a support ticket for this?"

_TICKET_REQUEST = re.compile(
    r"\b("
    r"(?:create|raise|open|log|file|submit|make|lodge)\s+(?:a\s+|an\s+|me\s+a\s+)?(?:support\s+)?(?:ticket|case|complaint)|"
    r"support\s+ticket|"
    r"(?:talk|speak)\s+(?:to|with)\s+(?:a\s+|an\s+)?(?:human|agent|person|support)|"
    r"escalate"
    r")\b",
    re.IGNORECASE,
)
_YES = re.compile(
    r"^\W*(?:yes|yeah|yea|yep|yup|sure|ok|okay|y|please|pls|go\s+ahead|do\s+it|create\s+it|"
    r"of\s+course|absolutely|definitely|that\s+would\s+be\s+great|sounds\s+good)\b",
    re.IGNORECASE,
)
_NO = re.compile(r"\b(?:no|nope|nah|not\s+now|don'?t|do\s+not|never\s*mind|no\s+thanks)\b", re.IGNORECASE)
_DECLINE_EMAIL = re.compile(
    r"\b(?:no|nope|skip|rather\s+not|prefer\s+not|don'?t\s+(?:have|want)|do\s+not\s+(?:have|want)|"
    r"not\s+sharing|anonymous|without)\b",
    re.IGNORECASE,
)
_WORDS = re.compile(r"[^a-z0-9]+")


def ticket_settings(topic: Any) -> Optional[Mapping[str, Any]]:
    """The topic's ``ticket`` block, or None when it isn't a support-ticket skill."""
    block = getattr(topic, "ticket", None) if topic is not None else None
    return block if isinstance(block, Mapping) else None


def is_ticket_topic(topic: Any) -> bool:
    return ticket_settings(topic) is not None


def ticket_topic_name(topics: Mapping[str, Any]) -> Optional[str]:
    """The bot's support-ticket skill (config validation allows one)."""
    for name, cfg in (topics or {}).items():
        if is_ticket_topic(cfg):
            return name
    return None


def wants_ticket(text: str) -> bool:
    """An explicit request: "create a ticket", "talk to a human", "escalate"."""
    return bool(_TICKET_REQUEST.search(text or ""))


def accepts_offer(text: str) -> bool:
    """A yes to the bot's offer. "No", "not now" and "don't" win over a leading "ok"."""
    value = (text or "").strip()
    return bool(_YES.search(value)) and not _NO.search(value)


def declines_email(text: str) -> bool:
    return bool(_DECLINE_EMAIL.search(text or ""))


def _words(text: str) -> str:
    return " ".join(_WORDS.sub(" ", (text or "").lower()).split())


def offer_pending(last_assistant_text: str, offer_text: Optional[str]) -> bool:
    """The bot's previous reply offered a ticket.

    The answer prompt asks the model to end with the exact offer sentence,
    compared ignoring case and punctuation. A reply that ends with a
    question about a ticket also counts, in case the model rephrased it.
    """
    last = _words(last_assistant_text)
    if not last:
        return False
    offer = _words(offer_text or DEFAULT_TICKET_OFFER)
    if offer and offer in last:
        return True
    tail = (last_assistant_text or "").strip()
    return tail.endswith("?") and "ticket" in tail[-200:].lower()


def ticket_consent(user_input: str, last_assistant_text: str, topic: Any) -> bool:
    """The visitor asked for a ticket, or said yes to the bot's offer."""
    settings = ticket_settings(topic)
    if settings is None:
        return False
    if wants_ticket(user_input):
        return True
    return offer_pending(last_assistant_text, settings.get("offer_text")) and accepts_offer(user_input)
