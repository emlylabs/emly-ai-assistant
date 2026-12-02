"""List the models an OpenAI-compatible endpoint offers (``GET {base_url}/models``).

Used by the config page's model picker. Only model ids (and a display name
when the provider gives one) are returned, never the raw response, and
errors carry the status code only, so the call cannot be used to read
arbitrary content from the endpoint's host.

The key decision (``pick_key``) keeps a saved or deployment-wide API key
on the endpoint it already serves. Sending it to a URL typed into a draft
would let anyone who can edit the config collect the key.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import List, Optional
from urllib.parse import urlsplit

import httpx

from services.llm_settings import endpoint_host, is_endpoint_allowed

log = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(connect=5.0, read=15.0, write=10.0, pool=5.0)
# OpenRouter's list (several hundred models with descriptions) is ~2 MB.
MAX_BYTES = 8 * 1024 * 1024
MAX_MODELS = 2000
_ID_LIMIT = 200


class ModelListError(Exception):
    """Safe to show the admin. ``status`` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class ModelInfo:
    id: str
    name: Optional[str] = None

    def to_public(self) -> dict:
        out = {"id": self.id}
        if self.name and self.name != self.id:
            out["name"] = self.name
        return out


def _normalize(endpoint: Optional[str]) -> str:
    return (endpoint or "").strip().rstrip("/")


def same_endpoint(a: Optional[str], b: Optional[str]) -> bool:
    """Same scheme, host, port and path, ignoring case in scheme/host and a trailing slash."""
    pa, pb = urlsplit(_normalize(a)), urlsplit(_normalize(b))
    if not pa.scheme or not pb.scheme:
        return False
    return (
        pa.scheme.lower() == pb.scheme.lower()
        and (pa.hostname or "").lower() == (pb.hostname or "").lower()
        and pa.port == pb.port
        and pa.path == pb.path
    )


def check_endpoint(endpoint: str) -> str:
    """The endpoint without a trailing slash, or ``ModelListError``."""
    clean = _normalize(endpoint)
    parts = urlsplit(clean)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ModelListError("Enter the endpoint as a URL, e.g. https://api.openai.com/v1")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ModelListError("The endpoint URL can't contain credentials, a query or a fragment.")
    if not is_endpoint_allowed(clean):
        raise ModelListError(
            f"{endpoint_host(clean)} is not on this deployment's approved model endpoints (LLM_ENDPOINT_ALLOWLIST)."
        )
    return clean


def pick_key(endpoint: str, typed_key: Optional[str], saved_endpoint: Optional[str], saved_key: Optional[str]) -> str:
    """The key to send. A typed key always wins. The saved key only goes to its own endpoint."""
    typed = (typed_key or "").strip()
    if typed:
        return typed
    if saved_key and same_endpoint(endpoint, saved_endpoint):
        return saved_key
    if saved_key:
        raise ModelListError(
            "The saved API key is only sent to the endpoint it is saved for. "
            "Type the key for this endpoint to load its models."
        )
    raise ModelListError("Enter an API key to load this endpoint's models.")


def parse_models(payload) -> List[ModelInfo]:
    """``{"data": [{"id": ...}]}`` (OpenAI, OpenRouter, most servers) or a bare list."""
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ModelListError("The endpoint's /models answer isn't a model list.", status=502)
    seen = {}
    for row in rows:
        if isinstance(row, str):
            model_id, name = row, None
        elif isinstance(row, dict):
            model_id, name = row.get("id"), row.get("name")
        else:
            continue
        if not isinstance(model_id, str):
            continue
        model_id = model_id.strip()
        if not model_id or len(model_id) > _ID_LIMIT or not model_id.isprintable():
            continue
        clean_name = name.strip()[:_ID_LIMIT] if isinstance(name, str) and name.strip().isprintable() else None
        seen.setdefault(model_id, ModelInfo(model_id, clean_name))
        if len(seen) >= MAX_MODELS:
            break
    return sorted(seen.values(), key=lambda m: m.id.lower())


def fetch_models(endpoint: str, api_key: str, client_factory=None) -> List[ModelInfo]:
    """``GET {endpoint}/models`` with a bearer key. Redirects are not followed."""
    host = endpoint_host(endpoint)
    factory = client_factory or (lambda: httpx.Client(timeout=TIMEOUT, follow_redirects=False))
    try:
        with factory() as client:
            with client.stream(
                "GET",
                f"{endpoint}/models",
                headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            ) as response:
                status = response.status_code
                body = bytearray()
                if 200 <= status < 300:
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_BYTES:
                            raise ModelListError(f"{host} sent a model list that is too large.", status=502)
    except ModelListError:
        raise
    except httpx.HTTPError as exc:
        log.info("model list request failed host=%s error=%s", host, type(exc).__name__)
        raise ModelListError(f"Could not reach {host}.", status=502) from None
    if status in (401, 403):
        raise ModelListError(f"{host} rejected the API key ({status}).", status=400)
    if status == 404:
        raise ModelListError(f"{host} has no /models list. Type the model name instead.", status=400)
    if 300 <= status < 400:
        raise ModelListError(f"{host} redirected the request ({status}). Check the endpoint URL.", status=400)
    if not 200 <= status < 300:
        raise ModelListError(f"{host} answered {status}.", status=502)
    try:
        payload = json.loads(bytes(body))
    except ValueError:
        raise ModelListError(f"{host} did not answer with JSON. Check the endpoint URL.", status=502) from None
    return parse_models(payload)
