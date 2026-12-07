"""The request flow every helpdesk adapter shares (Template Method).

``_request`` fixes the order: auth headers, send, one retry on 401 when
the auth strategy allows it, then map a failure to ``HelpdeskError``.
Subclasses supply ``provider_id``, the base URL, and ``error_code``.
"""
from __future__ import annotations

from typing import Any, Optional

from helpdesk.auth import AuthStrategy
from helpdesk.contracts import HelpdeskAuthError, HelpdeskError
from integrations.common.http import make_client, read_json_any, send


class BaseHelpdeskAdapter:
    provider_id = "helpdesk"

    def __init__(
        self,
        auth: AuthStrategy,
        base_url: str,
        client_factory=None,
        extra_headers: Optional[dict] = None,
    ):
        self._auth = auth
        self._base = base_url.rstrip("/")
        self._client_factory = client_factory or make_client
        self._extra = dict(extra_headers or {})

    # --- hooks -----------------------------------------------------------

    def error_code(self, payload: Any) -> str:
        """The vendor's short error code from a failed response body, or ""."""
        if isinstance(payload, dict):
            for key in ("errorCode", "code", "error", "message", "description"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()[:200]
        return ""

    # --- template --------------------------------------------------------

    async def _send(self, method: str, path: str, *, params=None, json_body=None):
        headers = {"Accept": "application/json", **self._extra, **(await self._auth.headers())}
        return await send(
            self._client_factory,
            method,
            f"{self._base}{path}",
            headers=headers,
            params=params,
            json_body=json_body,
        )

    async def _call(self, method: str, path: str, *, params=None, json_body=None):
        """The response, whatever its status, after at most one retry on a 401."""
        response = await self._send(method, path, params=params, json_body=json_body)
        if response.status_code == 401 and await self._auth.retry_after_unauthorized():
            response = await self._send(method, path, params=params, json_body=json_body)
        return response

    async def _request(self, method: str, path: str, *, params=None, json_body=None):
        response = await self._call(method, path, params=params, json_body=json_body)
        self._raise_for_status(response)
        return response

    def _raise_for_status(self, response) -> None:
        if 200 <= response.status_code < 300:
            return
        code = self.error_code(read_json_any(response)) or str(response.status_code)
        message = f"{self.provider_id} {code}"
        if response.status_code in (401, 403):
            raise HelpdeskAuthError(message)
        raise HelpdeskError(message)
