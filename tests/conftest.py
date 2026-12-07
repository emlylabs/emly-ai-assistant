"""Test-suite-wide setup.

Runs before any test module imports. Pins config knobs that would otherwise
trip on the developer's local environment (real DATA_DIR, real DB, embedded
Qdrant) so unit tests run against a fully synthetic stack.

Tests that need a real DB use the ``isolated_db`` fixture from this file.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

# These must be set BEFORE any project module imports, since config.py reads
# them at import time and db/db.py runs migrations against the configured URL.
_TEST_DATA_DIR = Path(tempfile.gettempdir()) / "ai-assistant-tests"
_TEST_DATA_DIR.mkdir(parents=True, exist_ok=True)

# Unset MODE means production (S8); tests opt into dev unless they set it.
os.environ.setdefault("MODE", "dev")
os.environ.setdefault("DATA_DIR", str(_TEST_DATA_DIR))
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DATA_DIR}/test.db")
os.environ.setdefault("JOB_ID", "test-bot")
os.environ.setdefault("AUTH_LOCAL_KEYS_DIR", str(_TEST_DATA_DIR / "auth_keys"))
# Disable embedded issuer side-effects during model-only tests so importing
# models.admin_users doesn't trigger any auth-flow init.
os.environ.setdefault("AUTH_LOCAL_ISSUER_ENABLED", "false")
# A fixed, valid Fernet key so tests (and app subprocesses booted with
# MODE=prod, which requires one) don't depend on a key file in DATA_DIR.
os.environ.setdefault("BOT_SECRETS_KEY", "q2mQkqG3o2bM4ZtU0yW0u0dJc8B5m2V7m3w1v9yJ0Hc=")  # gitleaks:allow (test fixture / not a secret)


import pytest


@pytest.fixture
def isolated_db():
    """Yields a fresh transaction that's rolled back at the end of the test.

    Use for any test that touches Peewee models. State is NOT visible across
    tests; each test sees an empty schema-loaded DB.
    """
    from db.db import DB
    from models.admin_audit_log import AdminAuditLog
    from models.admin_users import AdminUser
    from models.admin_bot_memberships import AdminBotMembership
    from models.pending_admins import PendingAdmin
    from models.local_credentials import LocalCredential

    DB.connect(reuse_if_open=True)
    # Wipe tables so each test starts clean. Can't use a transaction-rollback
    # fixture because some helpers (touch_login, link_to_idp) would happen
    # inside the rolled-back txn; simpler to delete + restart.
    from models.workspaces import DEFAULT_WORKSPACE_ID, Workspace, WorkspaceMembership

    def _wipe():
        for model in (AdminAuditLog, LocalCredential, AdminBotMembership, WorkspaceMembership,
                      PendingAdmin, AdminUser):
            try:
                model.delete().execute()
            except Exception:  # table may not exist yet on first run
                pass
        try:
            Workspace.delete().where(Workspace.id != DEFAULT_WORKSPACE_ID).execute()
        except Exception:
            pass

    _wipe()
    yield DB
    _wipe()


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    """Rate-limit counters are process-global; start every test clean so a
    burst in one test can't 429 another."""
    from services.auth.ratelimit import limiter

    limiter.reset()
    yield
    limiter.reset()
