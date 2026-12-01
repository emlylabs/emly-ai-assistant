"""What a token source needs from a connection table. Both CRM and helpdesk tables provide it."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional, Protocol


class TokenStore(Protocol):
    def get_row(self, connection_id: str) -> Optional[Any]:
        """The stored connection, or None when it was deleted."""

    def save_tokens(
        self,
        connection_id: str,
        *,
        access_token: str,
        refresh_token: str,
        issued_at: datetime,
        expires_in: int,
        expires_at: datetime,
        api_domain: Optional[str] = None,
        scopes: Optional[str] = None,
    ) -> None:
        """Persist a refreshed token set."""

    def record_error(self, connection_id: str, message: str) -> None:
        """Mark the connection failed with an admin-safe message."""
