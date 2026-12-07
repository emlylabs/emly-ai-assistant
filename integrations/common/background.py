"""Run an integration sync off the request thread, with its own DB connection."""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

log = logging.getLogger(__name__)


def run_with_db(coro_factory: Callable[[], Awaitable[None]], label: str) -> None:
    """Body of a sync thread: open the DB, run the coroutine, always close.

    The thread itself is started by the feature's dispatch module, so its
    name and arguments stay visible (and patchable) there.
    """
    from db.db import DB

    DB.connect(reuse_if_open=True)
    try:
        asyncio.run(coro_factory())
    except Exception:
        log.exception("%s failed", label)
    finally:
        if not DB.is_closed():
            DB.close()
