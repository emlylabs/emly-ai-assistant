"""Zoho Desk OAuth: the shared Zoho accounts flow with Desk scopes."""
from __future__ import annotations

from helpdesk.contracts import HelpdeskAuthError
from helpdesk.providers import ZOHO_DESK_SCOPES
from integrations.common.zoho import ZohoAccountsOAuth


class ZohoDeskOAuth(ZohoAccountsOAuth):
    auth_error = HelpdeskAuthError
    default_scopes = ZOHO_DESK_SCOPES
