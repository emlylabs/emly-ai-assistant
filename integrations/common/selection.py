"""Read a form's provider selection (``trigger.crm_providers``, ``trigger.helpdesk_providers``)."""
from __future__ import annotations

from typing import Iterable, Optional


def select_known(value, known: Iterable[str], absent: Optional[tuple] = None) -> Optional[tuple]:
    """The providers ``value`` names, in order, deduplicated.

    ``None`` (the key is absent) returns ``absent``; each feature decides
    whether that means "all" (``None``) or "none" (``()``). A list, or a
    comma-separated string, names providers; unknown names are dropped.
    Any other value is treated as "none" so a malformed setting never
    widens where data goes.
    """
    if value is None:
        return absent
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        return ()
    allowed = set(known)
    chosen = []
    for item in items:
        name = item.strip().lower() if isinstance(item, str) else ""
        if name in allowed and name not in chosen:
            chosen.append(name)
    return tuple(chosen)
