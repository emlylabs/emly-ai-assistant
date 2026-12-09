"""Workspace invitations — the one place the invite rules live.

Who may invite whom (``docs/plans/workspaces-and-roles.md`` §1):

=================  =======================  =====================
Inviter            as Workspace Admin       as Bot Admin
=================  =======================  =====================
Superadmin         any workspace            any workspace
Workspace Admin    no                       own workspace only
Bot Admin          no                       no
=================  =======================  =====================

The superadmin is never invited: it comes from
``AUTH_BOOTSTRAP_SUPERADMIN_EMAIL`` only.

An invite is a ``pending_admin`` row (``kind='workspace_invite'``) with a
URL token. The email links to ``/accept-invite?token=…``, which sends a
signed-out recipient to the login page; after sign-in the invite is
accepted (``services.auth.user_resolver.apply_workspace_invite``).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, List, Optional

from models.admin_bot_memberships import AdminBotMemberships, GRANTABLE_ROLES
from models.admin_users import AdminUserModel, AdminUsers
from models.bots import Bots
from models.pending_admins import KIND_WORKSPACE_INVITE, PendingAdminModel, PendingAdmins
from models.workspaces import WS_ROLE_ADMIN, WS_ROLE_MEMBER, WorkspaceModel, Workspaces

log = logging.getLogger(__name__)

# API-facing invite roles → workspace_membership.role
INVITE_ROLE_WORKSPACE_ADMIN = "admin"
INVITE_ROLE_BOT_ADMIN = "bot_admin"
INVITE_ROLES = (INVITE_ROLE_WORKSPACE_ADMIN, INVITE_ROLE_BOT_ADMIN)

MAX_EMAILS_PER_REQUEST = 50


class InviteError(Exception):
    """Refused for the whole request (authority or bad bot list)."""

    def __init__(self, code: str, status_code: int = 400, **extra):
        super().__init__(code)
        self.code = code
        self.status_code = status_code
        self.extra = extra


@dataclass
class InviteOutcome:
    email: str
    # invited | updated | already_member | already_invited | is_superadmin | invalid
    status: str
    pending: Optional[PendingAdminModel] = None
    email_queued: bool = False


def check_invite_authority(inviter: AdminUserModel, workspace: WorkspaceModel, role: str) -> None:
    from services.authz import is_workspace_admin

    if role not in INVITE_ROLES:
        raise InviteError("invalid_role", roles=list(INVITE_ROLES))
    if inviter.is_superadmin:
        return
    if role == INVITE_ROLE_WORKSPACE_ADMIN:
        raise InviteError("cannot_invite_role", 403, role=role)
    if not is_workspace_admin(inviter, workspace.id):
        raise InviteError("not_workspace_admin", 403)


def resolve_bot_grants(workspace: WorkspaceModel, role: str,
                       bots: Iterable[tuple[str, str]]) -> List[dict]:
    """Validate ``(bot_ref, bot_role)`` pairs: each bot live and in this
    workspace. Bot Admin invites need at least one; Workspace Admin
    invites carry none (they reach every bot)."""
    if role == INVITE_ROLE_WORKSPACE_ADMIN:
        return []
    out: List[dict] = []
    seen: set[str] = set()
    for ref, bot_role in bots:
        bot = Bots.get_by_id(ref) or Bots.get_by_slug(ref)
        if bot is None or bot.is_deleted or bot.workspace_id != workspace.id:
            raise InviteError("invalid_bot", bot=ref)
        if bot_role not in GRANTABLE_ROLES:
            raise InviteError("invalid_bot_role", bot=ref, roles=list(GRANTABLE_ROLES))
        if bot.id not in seen:
            seen.add(bot.id)
            out.append({"bot_id": bot.id, "role": bot_role})
    if not out:
        raise InviteError("bot_required")
    return out


def _is_superadmin_email(email: str) -> bool:
    from services.auth.bootstrap import bootstrap_superadmin_email

    if email == bootstrap_superadmin_email():
        return True
    existing = AdminUsers.get_by_email(email)
    return bool(existing is not None and existing.is_superadmin)


def _already_has_access(email: str, workspace: WorkspaceModel, ws_role: str,
                        grants: List[dict]) -> bool:
    existing = AdminUsers.get_by_email(email)
    if existing is None:
        return False
    m = Workspaces.get_membership(existing.id, workspace.id)
    if m is None:
        return False
    if m.role == WS_ROLE_ADMIN:
        return True  # nothing an invite could add
    if ws_role == WS_ROLE_ADMIN:
        return False  # member → admin is an upgrade
    for g in grants:
        have = AdminBotMemberships.get(existing.id, g["bot_id"])
        if have is None or (have.role == "viewer" and g["role"] == "admin"):
            return False
    return True


def _ttl_expiry() -> Optional[datetime]:
    import os

    try:
        days = int(os.environ.get("AUTH_PENDING_INVITE_TTL_DAYS", "30"))
    except (TypeError, ValueError):
        days = 30
    return datetime.utcnow() + timedelta(days=days) if days > 0 else None


def invite_one(*, inviter: AdminUserModel, workspace: WorkspaceModel, email: str,
               role: str, grants: List[dict]) -> InviteOutcome:
    """Create (or refresh) one invite. Authority and ``grants`` must
    already be checked (``check_invite_authority`` / ``resolve_bot_grants``)."""
    from services.audit import audit

    email = (email or "").strip().lower()
    if _is_superadmin_email(email):
        return InviteOutcome(email=email, status="is_superadmin")
    ws_role = WS_ROLE_ADMIN if role == INVITE_ROLE_WORKSPACE_ADMIN else WS_ROLE_MEMBER
    if _already_has_access(email, workspace, ws_role, grants):
        return InviteOutcome(email=email, status="already_member")

    existing = next(
        (p for p in PendingAdmins.list_pending_for_email(email, kind=KIND_WORKSPACE_INVITE)
         if p.target_workspace_id == workspace.id),
        None,
    )
    if existing is not None and existing.workspace_role == WS_ROLE_ADMIN and not inviter.is_superadmin:
        # The superadmin already invited them as Workspace Admin; a
        # Workspace Admin can't rewrite that into a Bot Admin invite.
        return InviteOutcome(email=email, status="already_invited")
    if existing is not None:
        pending = PendingAdmins.update_workspace_invite(
            existing.id, invited_by=inviter.id, workspace_role=ws_role, bot_assignments=grants,
            expires_at=_ttl_expiry())
        status = "updated"
    else:
        pending = PendingAdmins.create_workspace_invite(
            email=email, invited_by=inviter.id, workspace_id=workspace.id,
            workspace_role=ws_role, bot_assignments=grants)
        status = "invited"
    log.info("invite.%s by=%s pending=%s workspace=%s role=%s bots=%d",
             "created" if status == "invited" else "updated",
             inviter.id, pending.id, workspace.id, role, len(grants))
    audit(
        "invite.created" if status == "invited" else "invite.updated",
        admin_id=inviter.id,
        target_type="pending_admin",
        target_id=pending.id,
        payload={"email": email, "workspace_id": workspace.id, "role": role,
                 "bot_ids": [g["bot_id"] for g in grants]},
    )
    queued = send_invite_email(pending, inviter)
    return InviteOutcome(email=email, status=status, pending=pending, email_queued=queued)


def describe_invite(pending: PendingAdminModel) -> tuple[str, str]:
    """``(subject line target, role label)`` for the email and the UI."""
    ws = Workspaces.get_including_deleted(pending.target_workspace_id or "")
    ws_name = ws.name if ws else "a workspace"
    if pending.workspace_role == WS_ROLE_ADMIN:
        return ws_name, "Workspace Admin"
    names = [b.name for b in (Bots.get_by_id(e.get("bot_id") or "") for e in pending.bot_assignments)
             if b is not None]
    target = f"{ws_name} ({', '.join(names)})" if names else ws_name
    return target, "Bot Admin"


def send_invite_email(pending: PendingAdminModel, inviter: AdminUserModel) -> bool:
    if not pending.token:
        return False
    try:
        from services.invite_email import schedule_invite_email

        space_name, role_label = describe_invite(pending)
        return schedule_invite_email(pending_id=pending.id, inviter_id=inviter.id,
                                     space_name=space_name, role=role_label)
    except Exception:
        log.exception("schedule_invite_email failed for pending=%s", pending.id)
        return False


def invite_many(*, inviter: AdminUserModel, workspace: WorkspaceModel, emails: List[str],
                role: str, bots: Iterable[tuple[str, str]]) -> List[InviteOutcome]:
    """Bulk entry point. Authority and bots are checked once for the
    request (``InviteError``); each email then gets its own outcome."""
    from pydantic import TypeAdapter, ValidationError
    from pydantic import EmailStr

    check_invite_authority(inviter, workspace, role)
    grants = resolve_bot_grants(workspace, role, bots)
    if len(emails) > MAX_EMAILS_PER_REQUEST:
        raise InviteError("too_many_emails", limit=MAX_EMAILS_PER_REQUEST)
    adapter = TypeAdapter(EmailStr)
    out: List[InviteOutcome] = []
    seen: set[str] = set()
    for raw in emails:
        email = (raw or "").strip().lower()
        if not email or email in seen:
            continue
        seen.add(email)
        try:
            adapter.validate_python(email)
        except ValidationError:
            out.append(InviteOutcome(email=email, status="invalid"))
            continue
        out.append(invite_one(inviter=inviter, workspace=workspace, email=email,
                              role=role, grants=grants))
    return out
