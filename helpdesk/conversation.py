"""File a ticket from a whole conversation, after the visitor agreed to one.

The support-ticket skill calls ``schedule_conversation_ticket`` once it has
the visitor's email (or the fallback). Everything after that runs off the
chat thread: load the conversation, have the bot's model write the ticket
(``drafting``), then open it in each selected helpdesk, or add it to the
ticket this chat already has (``SessionTicketStrategy``).
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any, Dict, Optional

from helpdesk.capture import conversation_url, recent_transcript
from helpdesk.contracts import SupportRequest
from helpdesk.drafting import ConversationTicketDrafter, DraftOptions
from helpdesk.providers import selected_helpdesks
from integrations.common.background import run_with_db

log = logging.getLogger(__name__)

# Whole conversations, capped. The drafter keeps the newest text if it's long.
CONVERSATION_TURNS = 200


@dataclass(frozen=True)
class ConversationTicketJob:
    bot_id: str
    user_id: str
    session_id: str
    email: str
    anonymous: bool
    settings: Dict[str, Any]
    providers: tuple


def _visitor_name(bot_id: str, user_id: str) -> str:
    try:
        from models.emly_users import EMLYUsers

        user = EMLYUsers.get_user_by_id(bot_id, user_id)
    except Exception:
        return ""
    if user is None:
        return ""
    parts = [getattr(user, "first_name", None), getattr(user, "last_name", None)]
    return " ".join(p.strip() for p in parts if isinstance(p, str) and p.strip())[:120]


def build_request(job: ConversationTicketJob) -> SupportRequest:
    return SupportRequest(
        email=job.email,
        name="" if job.anonymous else _visitor_name(job.bot_id, job.user_id),
        form_title="Support chat",
        session_id=job.session_id,
        conversation_url=conversation_url(job.bot_id, job.session_id),
        transcript=recent_transcript(job.bot_id, job.user_id, job.session_id, limit=CONVERSATION_TURNS),
    )


async def file_conversation_ticket(job: ConversationTicketJob, drafter=None, facade_factory=None) -> None:
    """Draft the ticket and send it to each selected, ready helpdesk."""
    from helpdesk.facade import TicketSyncFacade
    from helpdesk.strategy import SessionTicketStrategy
    from models.helpdesk_connections import HelpdeskSessionTickets, HelpdeskTickets

    request = build_request(job)
    options = DraftOptions.from_settings(job.settings, anonymous=job.anonymous)
    draft = (drafter or ConversationTicketDrafter()).draft(job.bot_id, request, options)
    strategy = SessionTicketStrategy(draft, HelpdeskSessionTickets, HelpdeskTickets)
    facade = facade_factory(strategy) if facade_factory else TicketSyncFacade(strategy=strategy)
    await facade.sync_bot(job.bot_id, request, job.providers)
    log.info("conversation ticket filed bot=%s status=%s", job.bot_id, draft.status.value)


def schedule_conversation_ticket(
    bot_id: str,
    user_id: str,
    session_id: str,
    email: str,
    settings: Optional[Dict[str, Any]],
    *,
    anonymous: bool = False,
) -> bool:
    """Start the background job. False when no selected helpdesk is ready. Never raises."""
    try:
        settings = dict(settings or {})
        providers = selected_helpdesks(settings.get("helpdesk_providers"))
        if not providers:
            log.info("conversation ticket not filed bot=%s: the ticket skill picks no helpdesk", bot_id)
            return False
        from models.helpdesk_connections import HelpdeskConnections

        if not HelpdeskConnections.has_syncable(bot_id, providers):
            log.info("conversation ticket not filed bot=%s: no selected helpdesk is ready", bot_id)
            return False
        job = ConversationTicketJob(bot_id, user_id, session_id, email, anonymous, settings, providers)
        threading.Thread(target=_run, args=(job,), name="helpdesk-conversation-ticket", daemon=True).start()
        return True
    except Exception:
        log.exception("conversation ticket could not be scheduled bot=%s", bot_id)
        return False


def _run(job: ConversationTicketJob) -> None:
    run_with_db(lambda: file_conversation_ticket(job), f"conversation ticket bot={job.bot_id}")
