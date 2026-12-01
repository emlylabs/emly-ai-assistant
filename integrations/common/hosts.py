"""Host checks and the public origin, shared by every integration.

Hosts an admin can point us at are validated before any secret is sent
to them, so a poisoned row cannot turn a sync into a request to an
arbitrary server.
"""
from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

_LOCAL_BASE = "http://localhost:8080"


def public_base_url() -> str:
    """The origin baked into OAuth redirects. ``PUBLIC_BASE_URL`` wins."""
    for key in ("PUBLIC_BASE_URL", "APP_BASE_URL"):
        raw = (os.environ.get(key) or "").strip()
        if raw:
            return raw.rstrip("/")
    return _LOCAL_BASE


def public_base_configured() -> bool:
    return bool((os.environ.get("PUBLIC_BASE_URL") or "").strip() or (os.environ.get("APP_BASE_URL") or "").strip())


def plain_https_host(url: str) -> str:
    """The lowercase host of a bare https origin (a trailing ``/`` is fine), or ""."""
    parsed = urlsplit((url or "").strip())
    try:
        port = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or port not in (None, 443)
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
    ):
        return ""
    host = (parsed.hostname or "").lower()
    if not host or not all(HOST_LABEL.match(label) for label in host.split(".")):
        return ""
    return host


def subdomain_origin(subdomain: str, suffix: str) -> str:
    """``https://{subdomain}{suffix}`` for one DNS label, or raise ValueError.

    ``suffix`` is fixed by the caller (``.zendesk.com``). The admin types
    only the label, and a dot, port, ``@``, slash or anything outside
    ``[a-z0-9-]`` is refused, so the host cannot leave the vendor's domain.
    """
    label = (subdomain or "").strip()
    if not HOST_LABEL.match(label):
        raise ValueError("subdomain is not valid. Use only the part before " + suffix)
    return f"https://{label}{suffix}"
