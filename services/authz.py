"""Centralised authorization predicates.

Pure functions of ``(admin, target)`` — never reads the request. Routes call
these to gate access; an ``HTTPException`` is the only way these functions fail.

Roles (see ``docs/plans/workspaces-and-roles.md``):

* **Superadmin** — ``admin_user.is_superadmin``; exactly one per app, the
  bootstrap user. Bypasses every check. When the bypass is what let them
  in, it is audited as ``authz.superadmin_bypass`` (G4a).
* **Workspace Admin** — ``workspace_membership.role == 'admin'``. Passes
  every bot check (owner level) for bots in that workspace; audited as
  ``authz.workspace_admin_access`` when their own bot grant wouldn't do.
* **Bot Admin** — ``admin_bot_membership`` rows. Bot-level ranks:
  ``owner`` (only reachable as Workspace Admin) ⊇ ``admin`` ⊇ ``viewer``.
  A legacy ``owner`` bot row counts as ``admin``.
"""

from __future__ import annotations

import logging
import threading
import time

from fastapi import HTTPException, status

from models.admin_bot_memberships import (
    AdminBotMembershipModel,
    AdminBotMemberships,
    ROLES,
)
from models.admin_users import AdminUserModel
from models.workspaces import WS_ROLE_ADMIN, Workspaces

log = logging.getLogger(__name__)

# Role tiers — each higher tier passes the checks of every lower tier.
_WRITER_ROLES = {"owner", "admin"}
_READER_ROLES = {"owner", "admin", "viewer"}


def _forbidden(code: str, **extra) -> HTTPException:
    body = {"code": code}
    body.update(extra)
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=body)


def deny(admin: AdminUserModel, code: str, bot_id: str | None = None, *, detail=None,
         **extra) -> HTTPException:
    """Audit an authorization denial (``authz.denied``) and return the 403.

    Every ``require_*`` check goes through here, and so should any route
    that refuses access itself, so denials are recorded centrally with the
    caller's IP and user agent. ``detail`` overrides the response body for
    routes whose clients expect an existing one; the audit row always
    carries ``code`` and ``extra``."""
    try:
        from services.audit import audit

        audit("authz.denied", admin_id=admin.id, bot_id=bot_id, success=False,
              payload={"code": code, **extra})
    except Exception:  # auditing must never change the response
        log.debug("authz.denied audit failed", exc_info=True)
    if detail is not None:
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
    if bot_id is not None:
        extra = {"bot_id": bot_id, **extra}
    return _forbidden(code, **extra)


# -------- superadmin bypass audit (G4a) --------

# One ``authz.superadmin_bypass`` row per admin, bot and route per window,
# so browsing a bot's pages doesn't flood the log. Per process.
SUPERADMIN_AUDIT_WINDOW_SECONDS = 600
_RANK = {"viewer": 1, "admin": 2, "owner": 3}
_bypass_seen: dict[tuple, float] = {}
_bypass_lock = threading.Lock()


def _audit_superadmin_bypass(admin: AdminUserModel, bot_id: str, needed: str) -> None:
    """Record that a superadmin reached bot data through the bypass, i.e.
    their own membership (if any) wouldn't have let them in. Never raises."""
    try:
        membership = AdminBotMemberships.get(admin.id, bot_id)
        if membership is not None and _RANK.get(membership.role, 0) >= _RANK[needed]:
            return
        from services.audit import audit, current_request_route

        method, route = current_request_route()
        key = (admin.id, bot_id, method, route)
        now = time.monotonic()
        with _bypass_lock:
            last = _bypass_seen.get(key)
            if last is not None and now - last < SUPERADMIN_AUDIT_WINDOW_SECONDS:
                return
        audit("authz.superadmin_bypass", admin_id=admin.id, bot_id=bot_id,
              payload={"needed": needed, "method": method, "route": route})
        # Start the window only once the row is written (a fail-closed
        # failure raises above), so a failed write isn't followed by
        # unaudited access.
        with _bypass_lock:
            _bypass_seen[key] = now
            if len(_bypass_seen) > 10_000:
                cutoff = now - SUPERADMIN_AUDIT_WINDOW_SECONDS
                for k in [k for k, t in _bypass_seen.items() if t < cutoff]:
                    del _bypass_seen[k]
    except Exception as exc:
        from services.audit import AuditUnavailable

        if isinstance(exc, AuditUnavailable):
            raise  # fail closed: no unaudited superadmin access
        log.debug("authz.superadmin_bypass audit failed", exc_info=True)


def require_superadmin(admin: AdminUserModel) -> None:
    """Raises 403 unless the admin has the global ``is_superadmin`` flag."""
    if not admin.is_superadmin:
        raise deny(admin, "not_superadmin")


def require_member(admin: AdminUserModel, bot_id: str) -> AdminBotMembershipModel:
    """Returns the membership row if the admin has any role on the bot, else 403.

    Superadmins always pass; the membership row may not exist for them.
    Returns a synthetic ``AdminBotMembershipModel`` with role=``"owner"`` for
    superadmins so callers that need ``.role`` always get a value.
    """
    if admin.is_superadmin:
        _audit_superadmin_bypass(admin, bot_id, "viewer")
        return _synthetic_superadmin_membership(admin.id, bot_id)
    membership = AdminBotMemberships.get(admin.id, bot_id)
    if membership is not None and membership.role in _READER_ROLES:
        return membership
    if _workspace_admin_of_bot(admin, bot_id, "viewer"):
        return _synthetic_superadmin_membership(admin.id, bot_id)
    raise deny(admin, "not_member", bot_id)


def require_writer(admin: AdminUserModel, bot_id: str) -> AdminBotMembershipModel:
    """Returns the membership row if the admin can write to the bot, else 403.

    Owners and admins pass; viewers do not. Superadmins bypass.
    """
    if admin.is_superadmin:
        _audit_superadmin_bypass(admin, bot_id, "admin")
        return _synthetic_superadmin_membership(admin.id, bot_id)
    membership = AdminBotMemberships.get(admin.id, bot_id)
    if membership is not None and membership.role in _WRITER_ROLES:
        return membership
    if _workspace_admin_of_bot(admin, bot_id, "admin"):
        return _synthetic_superadmin_membership(admin.id, bot_id)
    raise deny(admin, "not_writer", bot_id)


def require_owner(admin: AdminUserModel, bot_id: str) -> AdminBotMembershipModel:
    """Owner level: the superadmin or a Workspace Admin of the bot's
    workspace, else 403. Bot Admins never reach it (delete the bot,
    manage its members, ...)."""
    if admin.is_superadmin:
        _audit_superadmin_bypass(admin, bot_id, "owner")
        return _synthetic_superadmin_membership(admin.id, bot_id)
    if _workspace_admin_of_bot(admin, bot_id, "owner"):
        return _synthetic_superadmin_membership(admin.id, bot_id)
    raise deny(admin, "not_owner", bot_id)


def has_role_at_least(admin: AdminUserModel, bot_id: str, role: str) -> bool:
    """Non-raising convenience for routes that need to branch on capability rather
    than gate. Returns True if the admin's role on ``bot_id`` is ≥ ``role``.

    Role ordering: owner(3) > admin(2) > viewer(1) > none(0).
    """
    if role not in ROLES:
        raise ValueError(f"unknown role: {role!r}")
    if admin.is_superadmin:
        _audit_superadmin_bypass(admin, bot_id, role)
        return True
    membership = AdminBotMemberships.get(admin.id, bot_id)
    if membership is not None and _bot_rank(membership.role) >= _RANK[role]:
        return True
    return _workspace_admin_of_bot(admin, bot_id, role)


def _bot_rank(role: str) -> int:
    """Rank of a bot membership row. Legacy ``owner`` rows count as
    ``admin``: owner level now belongs to Workspace Admins."""
    return min(_RANK.get(role, 0), _RANK["admin"])


# -------- workspaces --------


def bot_workspace_id(bot_id: str) -> str | None:
    from models.bots import Bot

    row = Bot.select(Bot.workspace_id).where(Bot.id == bot_id).first()
    return row.workspace_id if row is not None else None


def is_workspace_admin(admin: AdminUserModel, workspace_id: str | None) -> bool:
    """Superadmin, or ``role='admin'`` in ``workspace_id``. Not audited."""
    if admin.is_superadmin:
        return True
    if not workspace_id:
        return False
    m = Workspaces.get_membership(admin.id, workspace_id)
    return m is not None and m.role == WS_ROLE_ADMIN


_ws_access_seen: dict[tuple, float] = {}


def _workspace_admin_of_bot(admin: AdminUserModel, bot_id: str, needed: str) -> bool:
    """True when ``admin`` is a Workspace Admin of the bot's workspace.
    Audited (throttled like the superadmin bypass) because it's access
    beyond the admin's own bot grants."""
    ws_id = bot_workspace_id(bot_id)
    if not ws_id:
        return False
    m = Workspaces.get_membership(admin.id, ws_id)
    if m is None or m.role != WS_ROLE_ADMIN:
        return False
    try:
        from services.audit import audit, current_request_route

        method, route = current_request_route()
        key = (admin.id, bot_id, method, route)
        now = time.monotonic()
        with _bypass_lock:
            last = _ws_access_seen.get(key)
            fresh = last is None or now - last >= SUPERADMIN_AUDIT_WINDOW_SECONDS
            if fresh:
                _ws_access_seen[key] = now
                if len(_ws_access_seen) > 10_000:
                    cutoff = now - SUPERADMIN_AUDIT_WINDOW_SECONDS
                    for k in [k for k, t in _ws_access_seen.items() if t < cutoff]:
                        del _ws_access_seen[k]
        if fresh:
            audit("authz.workspace_admin_access", admin_id=admin.id, bot_id=bot_id,
                  payload={"needed": needed, "workspace_id": ws_id,
                           "method": method, "route": route})
    except Exception:
        log.debug("authz.workspace_admin_access audit failed", exc_info=True)
    return True


def workspace_role(admin: AdminUserModel, workspace_id: str) -> str | None:
    """``'superadmin'``, ``'admin'``, ``'member'`` or ``None``.

    A Bot Admin whose bot grant predates their workspace row still counts
    as ``member`` of that bot's workspace."""
    if admin.is_superadmin:
        return "superadmin"
    m = Workspaces.get_membership(admin.id, workspace_id)
    if m is not None:
        return m.role
    if visible_bot_ids(admin, workspace_id):
        return "member"
    return None


def require_workspace_member(admin: AdminUserModel, workspace_id: str) -> str:
    role = workspace_role(admin, workspace_id)
    if role is None:
        raise deny(admin, "not_workspace_member", workspace_id=workspace_id)
    return role


def require_workspace_admin(admin: AdminUserModel, workspace_id: str) -> None:
    if not is_workspace_admin(admin, workspace_id):
        raise deny(admin, "not_workspace_admin", workspace_id=workspace_id)


def visible_workspace_ids(admin: AdminUserModel) -> list[str]:
    """Workspaces the admin may open: all for the superadmin, else those
    with a membership row or a bot grant."""
    from models.bots import Bot

    if admin.is_superadmin:
        return [w.id for w in Workspaces.list()]
    ids = {m.workspace_id for m in Workspaces.list_for_admin(admin.id)}
    bot_ids = [m.bot_id for m in AdminBotMemberships.list_for_admin(admin.id)]
    if bot_ids:
        rows = Bot.select(Bot.workspace_id).where(
            Bot.id.in_(bot_ids) & (Bot.is_deleted == False)  # noqa: E712
        )
        ids.update(r.workspace_id for r in rows if r.workspace_id)
    live = {w.id for w in Workspaces.list()}
    return sorted(i for i in ids if i in live)


def visible_bot_ids(admin: AdminUserModel, workspace_id: str | None = None,
                    *, include_deleted: bool = False) -> set[str]:
    """Bots the admin can open. Workspace Admins (and the superadmin) see
    every bot in the workspace; Bot Admins see their grants. With no
    ``workspace_id`` the result spans every visible workspace."""
    from models.bots import Bot

    def _live(q):
        return q if include_deleted else q.where(Bot.is_deleted == False)  # noqa: E712

    if admin.is_superadmin:
        q = Bot.select(Bot.id)
        if workspace_id is not None:
            q = q.where(Bot.workspace_id == workspace_id)
        return {r.id for r in _live(q)}

    admin_ws = {m.workspace_id for m in Workspaces.list_for_admin(admin.id) if m.role == WS_ROLE_ADMIN}
    if workspace_id is not None:
        admin_ws &= {workspace_id}
    out: set[str] = set()
    if admin_ws:
        out |= {r.id for r in _live(Bot.select(Bot.id).where(Bot.workspace_id.in_(list(admin_ws))))}
    granted = [m.bot_id for m in AdminBotMemberships.list_for_admin(admin.id)]
    if granted:
        q = Bot.select(Bot.id).where(Bot.id.in_(granted))
        if workspace_id is not None:
            q = q.where(Bot.workspace_id == workspace_id)
        out |= {r.id for r in _live(q)}
    return out


def _synthetic_superadmin_membership(admin_id: str, bot_id: str) -> AdminBotMembershipModel:
    """Construct a virtual membership row for the superadmin bypass path.

    Returned to callers so they don't need to special-case ``None`` for
    superadmins. The ``id`` is empty (it's not a real DB row) and timestamps
    are sentinels — callers should never persist this object.
    """
    from datetime import datetime, timezone

    return AdminBotMembershipModel(
        id="",
        admin_id=admin_id,
        bot_id=bot_id,
        role="owner",
        created_at=datetime.fromtimestamp(0, tz=timezone.utc),
        updated_at=datetime.fromtimestamp(0, tz=timezone.utc),
    )


# -------- bot creation (C2) --------


def can_create_bots(admin: AdminUserModel, workspace_id: str | None = None) -> bool:
    """Superadmin anywhere; a Workspace Admin in their workspace. With no
    ``workspace_id``: whether the admin may create bots in any workspace
    (drives the "New bot" button). Bot Admins never create bots."""
    if admin.is_superadmin:
        return True
    if workspace_id is not None:
        return is_workspace_admin(admin, workspace_id)
    return any(m.role == WS_ROLE_ADMIN for m in Workspaces.list_for_admin(admin.id))


def require_bot_creator(admin: AdminUserModel, workspace_id: str | None = None) -> None:
    if not can_create_bots(admin, workspace_id):
        raise deny(admin, "bot_creation_not_allowed", workspace_id=workspace_id)
