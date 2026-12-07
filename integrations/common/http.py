"""Outbound HTTP for CRM and helpdesk integrations.

This is the only module under ``integrations``, ``crm`` or ``helpdesk``
that imports a network client, so the outbound-connection review has one
place to look.
"""
from __future__ import annotations

from typing import Any, Optional

import httpx

from channels.auth._http import DEFAULT_TIMEOUT
from integrations.common.errors import IntegrationError


def make_client() -> httpx.AsyncClient:
    # Token and API hosts are fixed. A redirect would be a different host,
    # which we do not follow.
    return httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, follow_redirects=False)


async def send(
    client_factory,
    method: str,
    url: str,
    *,
    headers: Optional[dict] = None,
    params: Optional[dict] = None,
    json_body: Any = None,
    form: Optional[dict] = None,
) -> httpx.Response:
    async with client_factory() as client:
        return await client.request(
            method,
            url,
            headers=headers,
            params=params,
            json=json_body,
            data=form,
        )


def read_json(response: httpx.Response) -> dict:
    try:
        payload = response.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def read_json_any(response: httpx.Response) -> Any:
    """The decoded body whatever its shape (some vendors answer with a list), or None."""
    try:
        return response.json()
    except Exception:
        return None


def error_code(payload: dict) -> str:
    for key in ("error", "code", "message", "status"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:200]
    return ""


def raise_for_status(response: httpx.Response, provider: str, error_cls: type = IntegrationError) -> None:
    """204 is an empty search, not a failure. Anything else outside 2xx is."""
    if response.status_code == 204 or 200 <= response.status_code < 300:
        return
    code = error_code(read_json(response)) or str(response.status_code)
    raise error_cls(f"{provider} {code}")
