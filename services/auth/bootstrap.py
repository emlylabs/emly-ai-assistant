"""First-boot superadmin provisioning.

Pre-stages the first admin in ``pending_admins`` from
``AUTH_BOOTSTRAP_SUPERADMIN_EMAIL`` and, when the embedded issuer is on,
seeds a ``bootstrap:<email>`` local credential.

The generated temporary password is **never logged**. It is written once
to ``{DATA_DIR}/bootstrap_password.txt`` (mode 0600) and only that path is
logged. The file is removed when the bootstrap credential is consumed on
first sign-in (see ``remove_bootstrap_password_file``).
"""

from __future__ import annotations

import logging
import os
import secrets
from pathlib import Path
from typing import Optional

from utils.private_files import write_private

log = logging.getLogger(__name__)

BOOTSTRAP_PASSWORD_FILENAME = "bootstrap_password.txt"


def _data_dir() -> Path:
    from config import DATA_DIR

    return Path(DATA_DIR)


def bootstrap_password_path(data_dir: Optional[Path] = None) -> Path:
    return (data_dir or _data_dir()) / BOOTSTRAP_PASSWORD_FILENAME


def _write_password_file(path: Path, email: str, password: str) -> None:
    """Write the temporary password with owner-only permissions (created
    0600, then renamed into place: see utils/private_files.py)."""
    write_private(path, (
        f"email: {email}\n"
        f"temporary_password: {password}\n"
        "This password must be changed on first sign-in. "
        "This file is deleted automatically after the first successful sign-in.\n"
    ).encode("utf-8"))


def remove_bootstrap_password_file(data_dir: Optional[Path] = None) -> None:
    """Delete the bootstrap password file if present. Never raises."""
    try:
        path = bootstrap_password_path(data_dir)
        if path.exists():
            path.unlink()
            log.info("[BOOTSTRAP] removed %s after first sign-in", path)
    except Exception:  # noqa: BLE001 — best-effort cleanup
        log.warning("[BOOTSTRAP] could not remove bootstrap password file", exc_info=True)


def bootstrap_pending_superadmin(data_dir: Optional[Path] = None) -> None:
    """Idempotent — runs on every boot. Behavior:

      - No admin yet, no pending row → create both, seed credential.
      - Pending row exists, ``AUTH_LOCAL_BOOTSTRAP_PASSWORD`` set →
        reconcile the credential to match the env (operator's env wins).
      - Pending row exists, env password unset → leave the existing
        credential alone (don't churn the random one).
      - Any admin row has ever existed (deleted ones included) → do
        nothing (S12). Password resets go through the change-password flow.
    """
    from models.admin_users import AdminUsers

    bootstrap_email = os.environ.get("AUTH_BOOTSTRAP_SUPERADMIN_EMAIL", "").strip().lower()
    if not bootstrap_email:
        return

    if AdminUsers.any_ever_existed():
        # S12: bootstrap only sets up an empty workspace. Once any admin
        # exists (deleted ones included), the env var stays inert, so
        # deleting the bootstrap superadmin isn't undone at the next boot.
        return

    from models.pending_admins import PendingAdmins
    from services.auth.issuer.factory import is_local_issuer_enabled

    if PendingAdmins.get_active_by_email(bootstrap_email) is None:
        PendingAdmins.create(
            email=bootstrap_email,
            invited_by=None,
            is_superadmin=True,
            bot_assignments=[],
        )

    if not is_local_issuer_enabled():
        return

    from models.local_credentials import LocalCredentials
    from services.auth.issuer.passwords import hash_password

    sentinel_id = f"bootstrap:{bootstrap_email}"
    env_password = os.environ.get("AUTH_LOCAL_BOOTSTRAP_PASSWORD", "").strip()
    existing_credential = LocalCredentials.get(sentinel_id)

    if existing_credential is None:
        # First-time provisioning: use env password if set, else generate.
        password = env_password or secrets.token_urlsafe(18)
        LocalCredentials.upsert(
            admin_id=sentinel_id,
            password_hash=hash_password(password),
            must_change=True,
        )
        if env_password:
            log.warning(
                "[BOOTSTRAP] superadmin %s — credential seeded from "
                "AUTH_LOCAL_BOOTSTRAP_PASSWORD env var",
                bootstrap_email,
            )
        else:
            path = bootstrap_password_path(data_dir)
            _write_password_file(path, bootstrap_email, password)
            log.warning(
                "[BOOTSTRAP] superadmin %s — temporary password written to %s "
                "(mode 0600; must be changed on first login; set "
                "AUTH_LOCAL_BOOTSTRAP_PASSWORD to use a known value instead)",
                bootstrap_email,
                path,
            )
    elif env_password:
        # Reconcile to env — the operator changed/added AUTH_LOCAL_BOOTSTRAP_PASSWORD
        # since the last boot, and the pending admin is still un-activated.
        LocalCredentials.upsert(
            admin_id=sentinel_id,
            password_hash=hash_password(env_password),
            must_change=True,
        )
        # A stale generated password no longer works; don't leave it lying around.
        remove_bootstrap_password_file(data_dir)
        log.warning(
            "[BOOTSTRAP] superadmin %s — credential reconciled to "
            "AUTH_LOCAL_BOOTSTRAP_PASSWORD env var",
            bootstrap_email,
        )
    else:
        log.info(
            "[BOOTSTRAP] superadmin %s — credential already provisioned; "
            "set AUTH_LOCAL_BOOTSTRAP_PASSWORD to reset to a known value",
            bootstrap_email,
        )


def bootstrap_superadmin_email() -> str:
    return os.environ.get("AUTH_BOOTSTRAP_SUPERADMIN_EMAIL", "").strip().lower()


def enforce_single_superadmin() -> None:
    """There is exactly one superadmin: the account of
    ``AUTH_BOOTSTRAP_SUPERADMIN_EMAIL``. Runs on every boot. Idempotent.

    * That account exists → it holds the flag; any other superadmin
      (left over from before workspaces) is demoted and made a Workspace
      Admin of the Default workspace so they keep reaching the existing
      bots. Each change is audited.
    * It doesn't exist yet (first sign-in pending, or the env names a
      person with no account), or it is disabled → nothing is changed, so
      the app can't end up with nobody able to act as superadmin; a
      warning is logged.
    """
    from models.admin_users import AdminUser, AdminUsers

    email = bootstrap_superadmin_email()
    supers = list(
        AdminUser.select().where(
            (AdminUser.is_superadmin == True) & AdminUser.deleted_at.is_null()  # noqa: E712
        )
    )
    owner = AdminUsers.get_by_email(email) if email else None
    if owner is None or not owner.is_active:
        if owner is not None:
            log.warning(
                "[BOOTSTRAP] the AUTH_BOOTSTRAP_SUPERADMIN_EMAIL account is disabled; "
                "leaving %d superadmin(s) unchanged. Enable it to enforce a single superadmin.",
                len(supers),
            )
        elif len(supers) > 1:
            log.warning(
                "[BOOTSTRAP] %d superadmins exist but AUTH_BOOTSTRAP_SUPERADMIN_EMAIL %s; "
                "leaving them unchanged", len(supers),
                "has no account yet" if email else "is unset",
            )
        return

    from models.workspaces import WS_ROLE_ADMIN, Workspaces

    def _audit(action: str, admin_id: str) -> None:
        try:
            from services.audit import audit

            audit(action, admin_id=None, target_type="admin", target_id=admin_id,
                  payload={"reason": "single_superadmin", "bootstrap_email": email})
        except Exception:
            log.warning("[BOOTSTRAP] audit of %s failed", action, exc_info=True)

    if not owner.is_superadmin:
        AdminUsers.set_superadmin(owner.id, True)
        log.warning("[BOOTSTRAP] %s is the configured superadmin; flag set", email)
        _audit("admin.superadmin_granted", owner.id)
    for row in supers:
        if row.id == owner.id:
            continue
        AdminUsers.set_superadmin(row.id, False)
        Workspaces.add_member(row.id, Workspaces.ensure_default().id, WS_ROLE_ADMIN)
        log.warning(
            "[BOOTSTRAP] demoted extra superadmin %s to Workspace Admin of Default "
            "(only %s may be superadmin)", row.email, email,
        )
        _audit("admin.superadmin_revoked", row.id)
