"""The one call the widget makes."""
from __future__ import annotations

import logging

from helpdesk.contracts import SupportRequest
from helpdesk.factory import HelpdeskProviderFactory
from helpdesk.strategy import OpenOrNoteStrategy, TicketSyncStrategy
from integrations.common.contact_fields import looks_like_email
from integrations.common.errors import IntegrationError

log = logging.getLogger(__name__)


class TicketSyncFacade:
    """Load a bot's selected, ready helpdesks and run the strategy on each.

    A failure is recorded on that connection and swallowed, so one broken
    helpdesk neither fails the form nor stops the others.
    """

    def __init__(self, factory=None, strategy: TicketSyncStrategy | None = None, connections=None):
        if connections is None:
            from models.helpdesk_connections import HelpdeskConnections

            connections = HelpdeskConnections
        if strategy is None:
            from models.helpdesk_connections import HelpdeskSessionTickets, HelpdeskTickets

            strategy = OpenOrNoteStrategy(HelpdeskTickets, HelpdeskSessionTickets)
        self._connections = connections
        self._factory = factory or HelpdeskProviderFactory.instance()
        self._strategy = strategy

    async def sync_bot(self, bot_id: str, request: SupportRequest, providers: tuple) -> None:
        """``providers`` is the form's helpdesk selection. Empty sends nothing."""
        if not providers or not looks_like_email((request.email or "").strip()):
            return
        for row in self._connections.list_syncable(bot_id, providers):
            try:
                provider = self._factory.build(row)
                ticket_id = await self._strategy.sync(provider, request, bot_id=bot_id, connection_id=row.id)
                if row.status != "connected" or row.last_error:
                    self._connections.mark_synced(row.id)
                log.info("helpdesk ticket synced bot=%s provider=%s ticket=%s", bot_id, row.provider, ticket_id)
            except Exception as exc:
                message = str(exc) if isinstance(exc, IntegrationError) else "ticket sync failed"
                try:
                    self._connections.record_error(row.id, message)
                except Exception:
                    log.exception("helpdesk error status could not be saved bot=%s", bot_id)
                log.exception("helpdesk sync failed bot=%s provider=%s", bot_id, row.provider)
