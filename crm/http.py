"""Outbound HTTP for Zoho CRM and Salesforce.

The network client lives in ``integrations.common.http``; this module
keeps the names the CRM code imports and makes ``CrmError`` the error.
"""
from __future__ import annotations

from crm.contracts import CrmError
from integrations.common.http import error_code, make_client, read_json, send
from integrations.common.http import raise_for_status as _raise_for_status

__all__ = ["error_code", "make_client", "raise_for_status", "read_json", "send"]


def raise_for_status(response, provider: str) -> None:
    """204 is an empty Zoho search, not a failure. Anything else outside 2xx is."""
    _raise_for_status(response, provider, CrmError)
