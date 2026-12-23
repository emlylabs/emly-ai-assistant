"""Workspaces: CRUD, members and invitations.

Roles (``docs/plans/workspaces-and-roles.md``):

* Superadmin — creates/renames/deletes workspaces, invites Workspace
  Admins and Bot Admins anywhere, changes member roles.
* Workspace Admin — sees and manages their workspace: invites Bot
  Admins, sets/removes members' bot grants, removes members.
* Bot Admin — sees the workspace (its own bots only); no management.

Routes live under ``/api/admin/workspaces``. The legacy singular
``/api/admin/workspace/...`` routes (platform settings, templates, crawl
monitor) are in ``routes/workspace.py``.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator

from db.db import DB
from models.admin_bot_memberships import AdminBotMemberships, GRANTABLE_ROLES
from models.admin_users import AdminUserModel, AdminUsers
from models.bots import Bots
from models.pending_admins import PendingAdmins
from models.workspaces import (
    WORKSPACE_ROLES,
    WS_ROLE_ADMIN,
    WS_ROLE_MEMBER,
    WorkspaceModel,
    Workspaces,
)
from services.audit import audit, audited_change
from services.auth.dependencies import get_admin
from services.auth.ratelimit import hit
from services.authz import (
    deny,
    require_superadmin,
    require_workspace_admin,
    require_workspace_member,
    visible_bot_ids,
    visible_workspace_ids,
    workspace_role,
)

log = logging.getLogger(__name__)
router = APIRouter()

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}[a-z0-9]$")


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class WorkspaceResponse(BaseModel):
    id: str
    slug: str
    name: str
    # The caller's role: superadmin | admin | member
    role: Optional[str] = None
    bot_count: int = 0
    member_count: Optional[int] = None
    created_at: datetime
    updated_at: datetime


class WorkspaceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    slug: str = Field(min_length=2, max_length=64)

    @field_validator("slug")
    @classmethod
    def _slug(cls, v: str) -> str:
        v = v.strip().lower()
        if not _SLUG_RE.match(v):
            raise ValueError("slug must be lowercase letters, digits and hyphens (2-64 chars)")
        return v


class WorkspacePatch(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class MemberBot(BaseModel):
    slug: str
    name: str
    role: str


class MemberResponse(BaseModel):
    admin_id: str
    email: str
    name: Optional[str] = None
    # superadmin | admin (Workspace Admin) | member (Bot Admin). The
    # superadmin can hold a member row (e.g. bots they created before
    # workspaces existed) but is always shown as what they are.
    role: str
    is_active: bool
    last_login_at: Optional[datetime] = None
    bots: List[MemberBot] = []
    joined_at: datetime
    # What the caller may do to this row. Nobody changes or removes the
    # superadmin or themselves; the routes below enforce the same rules.
    can_change_role: bool = False
    can_edit_bots: bool = False
    can_remove: bool = False


class InviteRow(BaseModel):
    """No token or link: those reach the invitee by email only."""

    id: str
    email: str
    role: str  # admin | bot_admin
    bots: List[MemberBot] = []
    invited_by_email: Optional[str] = None
    created_at: datetime
    expires_at: Optional[datetime] = None


class MembersResponse(BaseModel):
    members: List[MemberResponse]
    invites: List[InviteRow]


class BotGrant(BaseModel):
    bot: str = Field(min_length=1, max_length=255, description="bot id or slug")
    role: str = "admin"

    @field_validator("role")
    @classmethod
    def _role(cls, v: str) -> str:
        if v not in GRANTABLE_ROLES:
            raise ValueError(f"role must be one of {GRANTABLE_ROLES}")
        return v


class MemberPatch(BaseModel):
    # Superadmin only: admin <-> member.
    role: Optional[str] = None
    # Replace the member's bot grants in this workspace (Bot Admins).
    bots: Optional[List[BotGrant]] = None

    @field_validator("role")
    @classmethod
    def _role(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in WORKSPACE_ROLES:
            raise ValueError(f"role must be one of {WORKSPACE_ROLES}")
        return v


class InviteRequest(BaseModel):
    emails: List[str] = Field(min_length=1, max_length=50)
    # admin = Workspace Admin (superadmin only) | bot_admin
    role: str
    bots: List[BotGrant] = []


class InviteResult(BaseModel):
    email: str
    # invited | updated | already_member | already_invited | is_superadmin | invalid | resent
    status: str
    email_queued: bool = False


class InviteResponse(BaseModel):
    results: List[InviteResult]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolve(ref: str) -> WorkspaceModel:
    ws = Workspaces.resolve(ref)
    if ws is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "workspace_not_found"})
    return ws


def _to_response(ws: WorkspaceModel, admin: AdminUserModel, *, with_counts: bool = False) -> WorkspaceResponse:
    role = workspace_role(admin, ws.id)
    return WorkspaceResponse(
        id=ws.id, slug=ws.slug, name=ws.name, role=role,
        bot_count=len(visible_bot_ids(admin, ws.id)),
        member_count=len(Workspaces.list_members(ws.id)) if with_counts else None,
        created_at=ws.created_at, updated_at=ws.updated_at,
    )


def _member_bots(admin_id: str, ws_id: str) -> List[MemberBot]:
    out: List[MemberBot] = []
    for m in AdminBotMemberships.list_for_admin(admin_id):
        b = Bots.get_by_id(m.bot_id)
        if b is None or b.is_deleted or b.workspace_id != ws_id:
            continue
        out.append(MemberBot(slug=b.slug, name=b.name, role="admin" if m.role == "owner" else m.role))
    return out


def _member_response(viewer: AdminUserModel, target: AdminUserModel, m, ws_id: str) -> MemberResponse:
    locked = target.is_superadmin or target.id == viewer.id
    role = "superadmin" if target.is_superadmin else m.role
    return MemberResponse(
        admin_id=target.id, email=target.email, name=target.name, role=role,
        is_active=target.is_active, last_login_at=target.last_login_at,
        bots=_member_bots(target.id, ws_id) if role == WS_ROLE_MEMBER else [],
        joined_at=m.created_at,
        can_change_role=viewer.is_superadmin and not locked,
        can_edit_bots=role == WS_ROLE_MEMBER and not locked,
        can_remove=not locked and (viewer.is_superadmin or m.role == WS_ROLE_MEMBER),
    )


def _refuse_locked_target(admin: AdminUserModel, target: AdminUserModel, ws_id: str, action: str):
    """Nobody changes or removes the superadmin's or their own membership."""
    if target.is_superadmin:
        raise deny(admin, f"cannot_{action}_superadmin",
                   detail={"code": f"cannot_{action}_superadmin"}, workspace_id=ws_id)
    if target.id == admin.id:
        raise deny(admin, f"cannot_{action}_self",
                   detail={"code": f"cannot_{action}_self"}, workspace_id=ws_id)


def _invite_row(p) -> InviteRow:
    inviter = AdminUsers.get_by_id(p.invited_by) if p.invited_by else None
    bots = []
    for e in p.bot_assignments or []:
        b = Bots.get_by_id(e.get("bot_id") or "")
        if b is not None and not b.is_deleted:
            bots.append(MemberBot(slug=b.slug, name=b.name, role=e.get("role") or "admin"))
    return InviteRow(
        id=p.id, email=p.email,
        role="admin" if p.workspace_role == WS_ROLE_ADMIN else "bot_admin",
        bots=bots, invited_by_email=inviter.email if inviter else None,
        created_at=p.created_at, expires_at=p.expires_at,
    )


# ---------------------------------------------------------------------------
# Workspaces
# ---------------------------------------------------------------------------


@router.get("/workspaces", response_model=List[WorkspaceResponse])
def list_workspaces(admin: AdminUserModel = Depends(get_admin)):
    """Workspaces the caller can open (all of them for the superadmin)."""
    out = []
    for ws_id in visible_workspace_ids(admin):
        ws = Workspaces.get(ws_id)
        if ws is not None:
            out.append(_to_response(ws, admin, with_counts=admin.is_superadmin))
    return out


@router.post("/workspaces", response_model=WorkspaceResponse, status_code=status.HTTP_201_CREATED)
@audited_change
def create_workspace(payload: WorkspaceCreate, admin: AdminUserModel = Depends(get_admin)):
    require_superadmin(admin)
    if Workspaces.slug_taken(payload.slug):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "slug_taken"})
    ws = Workspaces.create(slug=payload.slug, name=payload.name.strip(), created_by=admin.id)
    audit("workspace.created", admin_id=admin.id, target_type="workspace", target_id=ws.id,
          payload={"slug": ws.slug, "name": ws.name})
    return _to_response(ws, admin, with_counts=True)


@router.get("/workspaces/{ws_ref}", response_model=WorkspaceResponse)
def get_workspace(ws_ref: str, admin: AdminUserModel = Depends(get_admin)):
    ws = _resolve(ws_ref)
    require_workspace_member(admin, ws.id)
    return _to_response(ws, admin, with_counts=True)


@router.patch("/workspaces/{ws_ref}", response_model=WorkspaceResponse)
@audited_change
def rename_workspace(ws_ref: str, payload: WorkspacePatch, admin: AdminUserModel = Depends(get_admin)):
    ws = _resolve(ws_ref)
    require_workspace_admin(admin, ws.id)
    Workspaces.rename(ws.id, payload.name.strip())
    audit("workspace.renamed", admin_id=admin.id, target_type="workspace", target_id=ws.id,
          payload={"from": ws.name, "to": payload.name.strip()})
    return _to_response(Workspaces.get(ws.id), admin, with_counts=True)


@router.delete("/workspaces/{ws_ref}", status_code=status.HTTP_204_NO_CONTENT)
@audited_change
def delete_workspace(ws_ref: str, admin: AdminUserModel = Depends(get_admin)):
    """Superadmin only, and only once it has no live bots."""
    from services.auth.email_codes import remove_orphan_signup_credential

    ws = _resolve(ws_ref)
    require_superadmin(admin)
    with DB.atomic():
        # Lock first, then count: bot creation takes the same lock before
        # inserting, so a bot can't appear between the check and the delete.
        if not Workspaces.lock_live(ws.id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "workspace_not_found"})
        if Bots.count_live_in_workspace(ws.id):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "workspace_has_bots"})
        revoked = PendingAdmins.list_pending_for_workspace(ws.id)
        for p in revoked:
            PendingAdmins.mark_revoked(p.id, admin.id)
        Workspaces.soft_delete(ws.id)
        for p in revoked:
            remove_orphan_signup_credential(p.email, reason="workspace_deleted")
    audit("workspace.deleted", admin_id=admin.id, target_type="workspace", target_id=ws.id,
          payload={"slug": ws.slug})


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------


@router.get("/workspaces/{ws_ref}/members", response_model=MembersResponse)
def list_members(ws_ref: str, admin: AdminUserModel = Depends(get_admin)):
    ws = _resolve(ws_ref)
    require_workspace_admin(admin, ws.id)
    members: List[MemberResponse] = []
    for m in Workspaces.list_members(ws.id):
        a = AdminUsers.get_by_id(m.admin_id)
        if a is None:
            continue
        members.append(_member_response(admin, a, m, ws.id))
    members.sort(key=lambda r: r.role != "superadmin")  # stable: superadmin first
    invites = [_invite_row(p) for p in PendingAdmins.list_pending_for_workspace(ws.id)]
    return MembersResponse(members=members, invites=invites)


@router.patch("/workspaces/{ws_ref}/members/{admin_id}", response_model=MemberResponse)
@audited_change
def update_member(ws_ref: str, admin_id: str, payload: MemberPatch,
                  admin: AdminUserModel = Depends(get_admin)):
    """Change a member's bot grants (Workspace Admin) or role (superadmin).
    Not the superadmin's row, and not your own."""
    from services.auth.user_resolver import grant_bot_admin

    ws = _resolve(ws_ref)
    require_workspace_admin(admin, ws.id)
    m = Workspaces.get_membership(admin_id, ws.id)
    target = AdminUsers.get_by_id(admin_id)
    if m is None or target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "member_not_found"})
    _refuse_locked_target(admin, target, ws.id, "change")
    if payload.role is not None and payload.role != m.role:
        # Only the superadmin makes or unmakes Workspace Admins.
        if not admin.is_superadmin:
            raise deny(admin, "cannot_change_role", detail={"code": "cannot_change_role"},
                       workspace_id=ws.id)
    grants = None
    if payload.bots is not None:
        grants = []
        for g in payload.bots:
            b = Bots.get_by_id(g.bot) or Bots.get_by_slug(g.bot)
            if b is None or b.is_deleted or b.workspace_id != ws.id:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                    detail={"code": "invalid_bot", "bot": g.bot})
            grants.append((b, g.role))
    new_role = payload.role or m.role
    if new_role != WS_ROLE_ADMIN and grants is not None and not grants:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail={"code": "bot_required",
                                    "hint": "remove the member instead of clearing every bot"})
    before_bots = [b.slug for b in _member_bots(admin_id, ws.id)]
    with DB.atomic():
        if payload.role is not None and payload.role != m.role:
            Workspaces.set_role(admin_id, ws.id, payload.role)
        if grants is not None:
            wanted = {b.id: role for b, role in grants}
            for existing in AdminBotMemberships.list_for_admin(admin_id):
                b = Bots.get_by_id(existing.bot_id)
                if b is not None and b.workspace_id == ws.id and b.id not in wanted:
                    AdminBotMemberships.revoke(admin_id, b.id)
            for b, role in grants:
                cur = AdminBotMemberships.get(admin_id, b.id)
                if cur is None:
                    grant_bot_admin(admin_id, b, role, created_by=admin.id)
                elif cur.role != role:
                    AdminBotMemberships.update_role(admin_id, b.id, role)
    audit("workspace.member_updated", admin_id=admin.id, target_type="admin", target_id=admin_id,
          payload={"workspace_id": ws.id, "role": {"before": m.role, "after": new_role},
                   "bots": {"before": before_bots, "after": [b.slug for b in _member_bots(admin_id, ws.id)]}})
    m = Workspaces.get_membership(admin_id, ws.id)
    return _member_response(admin, target, m, ws.id)


@router.delete("/workspaces/{ws_ref}/members/{admin_id}", status_code=status.HTTP_204_NO_CONTENT)
@audited_change
def remove_member(ws_ref: str, admin_id: str, admin: AdminUserModel = Depends(get_admin)):
    """Remove someone from the workspace (and their bot grants in it). The
    user account itself stays. A Workspace Admin can remove Bot Admins;
    removing another Workspace Admin is for the superadmin. Nobody removes
    the superadmin or themselves."""
    ws = _resolve(ws_ref)
    require_workspace_admin(admin, ws.id)
    m = Workspaces.get_membership(admin_id, ws.id)
    target = AdminUsers.get_by_id(admin_id)
    if m is None or target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "member_not_found"})
    _refuse_locked_target(admin, target, ws.id, "remove")
    if m.role == WS_ROLE_ADMIN and not admin.is_superadmin:
        raise deny(admin, "cannot_remove_workspace_admin",
                   detail={"code": "cannot_remove_workspace_admin"}, workspace_id=ws.id)
    Workspaces.remove_member(admin_id, ws.id)
    audit("workspace.member_removed", admin_id=admin.id, target_type="admin", target_id=admin_id,
          payload={"workspace_id": ws.id, "role": m.role})


# ---------------------------------------------------------------------------
# Invitations
# ---------------------------------------------------------------------------


@router.post("/workspaces/{ws_ref}/invites", response_model=InviteResponse, status_code=status.HTTP_201_CREATED)
@audited_change
def invite(ws_ref: str, payload: InviteRequest, admin: AdminUserModel = Depends(get_admin)):
    """Invite one or more emails. Superadmin: ``role`` admin or bot_admin.
    Workspace Admin: bot_admin only, in their own workspace. Each address
    gets its own result; authority and the bot list are checked once."""
    from services.workspace_invites import InviteError, invite_many

    ws = _resolve(ws_ref)
    require_workspace_admin(admin, ws.id)
    hit("admin_invite", admin.id)
    try:
        outcomes = invite_many(inviter=admin, workspace=ws, emails=payload.emails, role=payload.role,
                               bots=[(g.bot, g.role) for g in payload.bots])
    except InviteError as e:
        if e.status_code == 403:
            raise deny(admin, e.code, detail={"code": e.code, **e.extra}, workspace_id=ws.id)
        raise HTTPException(status_code=e.status_code, detail={"code": e.code, **e.extra})
    return InviteResponse(results=[
        InviteResult(email=o.email, status=o.status, email_queued=o.email_queued)
        for o in outcomes
    ])


def _workspace_invite(ws: WorkspaceModel, invite_id: str):
    p = PendingAdmins.get_by_id(invite_id)
    if p is None or p.target_workspace_id != ws.id or p.status != "pending":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "invite_not_found"})
    return p


@router.delete("/workspaces/{ws_ref}/invites/{invite_id}", status_code=status.HTTP_204_NO_CONTENT)
@audited_change
def revoke_invite(ws_ref: str, invite_id: str, admin: AdminUserModel = Depends(get_admin)):
    from routes.admin_admins import can_manage_invite

    ws = _resolve(ws_ref)
    require_workspace_admin(admin, ws.id)
    p = _workspace_invite(ws, invite_id)
    if not can_manage_invite(admin, p):
        raise deny(admin, "invite_revoke_not_authorized",
                   detail={"code": "invite_revoke_not_authorized"}, invite_id=p.id)
    PendingAdmins.mark_revoked(p.id, admin.id)
    audit("invite.revoked", admin_id=admin.id, target_type="pending_admin", target_id=p.id,
          payload={"email": p.email, "workspace_id": ws.id})
    from services.auth.email_codes import remove_orphan_signup_credential

    remove_orphan_signup_credential(p.email, reason="invite_revoked")


@router.post("/workspaces/{ws_ref}/invites/{invite_id}/resend", response_model=InviteResult)
@audited_change
def resend_invite(ws_ref: str, invite_id: str, admin: AdminUserModel = Depends(get_admin)):
    from routes.admin_admins import can_manage_invite
    from services.workspace_invites import send_invite_email

    ws = _resolve(ws_ref)
    require_workspace_admin(admin, ws.id)
    p = _workspace_invite(ws, invite_id)
    if not can_manage_invite(admin, p):
        raise deny(admin, "invite_resend_not_authorized",
                   detail={"code": "invite_resend_not_authorized"}, invite_id=p.id)
    hit("admin_invite", admin.id)
    queued = send_invite_email(p, admin)
    audit("invite.resent", admin_id=admin.id, target_type="pending_admin", target_id=p.id,
          payload={"email": p.email, "workspace_id": ws.id})
    return InviteResult(email=p.email, status="resent", email_queued=queued)
