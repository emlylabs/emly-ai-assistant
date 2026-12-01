"""Open helpdesk tickets off the request that submitted the form.

The visitor's response does not wait on a helpdesk. Nothing is scheduled
unless the form picked a helpdesk and that helpdesk is ready, so the usual
form path does not start a thread.
"""
from __future__ import annotations

import logging
import threading

from helpdesk.capture import request_from_widget
from helpdesk.contracts import SupportRequest
from helpdesk.facade import TicketSyncFacade
from integrations.common.background import run_with_db

log = logging.getLogger(__name__)


def schedule_widget_ticket(bot_id: str, payload, user=None, providers: tuple = ()) -> None:
    """``providers`` is the form's ``trigger.helpdesk_providers``. Empty does nothing."""
    try:
        if not providers:
            return
        from models.helpdesk_connections import HelpdeskConnections

        if not HelpdeskConnections.has_syncable(bot_id, providers):
            return
        request = request_from_widget(bot_id, payload, user)
        if request is None:
            return
        threading.Thread(
            target=_run_sync,
            args=(bot_id, request, tuple(providers)),
            name="helpdesk-ticket-sync",
            daemon=True,
        ).start()
    except Exception:
        log.exception("helpdesk ticket sync could not be scheduled bot=%s", bot_id)


def _run_sync(bot_id: str, request: SupportRequest, providers: tuple) -> None:
    run_with_db(
        lambda: TicketSyncFacade().sync_bot(bot_id, request, providers),
        f"helpdesk ticket sync bot={bot_id}",
    )
