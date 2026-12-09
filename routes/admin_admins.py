"""Admin lifecycle management — list/update/delete admins, manage pending invites.

Identity comes from the configured OIDC provider. People join through
invitations (``pending_admin`` rows with a URL token): workspace invites
from ``POST /workspaces/{ws}/invites`` (routes/workspaces.py) and single-bot
invites from ``POST /admins/invites`` below. The one superadmin comes from
``AUTH_BOOTSTRAP_SUPERADMIN_EMAIL`` and is never invited or promoted.

The ``/admins`` user-management routes are superadmin-only; the invite
routes check their own authority (``services/workspace_invites``).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr, Field, field_validator

from db.db import DB
from models.admin_bot_memberships import AdminBotMemberships, GRANTABLE_ROLES
from models.admin_users import AdminUserModel, AdminUsers
from models.bots import Bot, Bots
from models.pending_admins import (
    KIND_SPACE_INVITE,
    KIND_WORKSPACE_INVITE,
    STATUS_ACCEPTED,
    STATUS_PENDING,
    PendingAdminModel,
    PendingAdmins,
)
from services.audit import audit, audited_change
from services.auth.dependencies import get_admin
from services.auth.ratelimit import hit
from services.authz import deny, require_owner, require_superadmin
from models.workspaces import WS_ROLE_ADMIN, Workspaces

log = logging.getLogger(__name__)

router = APIRouter()


# -------- response models --------


class AdminListMembership(BaseModel):
    bot_id: str
    role: str


class AdminListWorkspace(BaseModel):
    workspace_id: str
    workspace_name: str
    role: str  # admin (Workspace Admin) | member (Bot Admin)


class AdminListItem(AdminUserModel):
    """Row in the admin list. Mirrors ``AdminUserModel`` plus the admin's
    bot memberships and workspaces so the list can show access without
    an extra fetch per row."""

    memberships: List[AdminListMembership] = []
    workspaces: List[AdminListWorkspace] = []


class AdminListResponse(BaseModel):
    admins: List[AdminListItem]
    pending: List[PendingAdminModel]


class AdminUpdateRequest(BaseModel):
    is_active: Optional[bool] = None
    # Kept so an old client gets a clear 400: the single superadmin comes
    # from AUTH_BOOTSTRAP_SUPERADMIN_EMAIL and can't be granted or removed.
    is_superadmin: Optional[bool] = None


# -------- listing --------


@router.get("/admins", response_model=AdminListResponse)
async def list_admins(admin: AdminUserModel = Depends(get_admin)) -> AdminListResponse:
    require_superadmin(admin)
    admins = AdminUsers.list()
    # Memberships on soft-deleted bots survive until purge (so a restore
    # keeps access); they must not inflate the "N bots" count.
    live_bot_ids = {
        row.id
        for row in Bot.select(Bot.id).where(Bot.is_deleted == False)  # noqa: E712
    }
    items: List[AdminListItem] = []
    for a in admins:
        mem = AdminBotMemberships.list_for_admin(a.id)
        wss = []
        for wm in Workspaces.list_for_admin(a.id):
            ws = Workspaces.get(wm.workspace_id)
            if ws is not None:
                wss.append(AdminListWorkspace(workspace_id=ws.id, workspace_name=ws.name, role=wm.role))
        items.append(
            AdminListItem(
                **a.model_dump(),
                memberships=[
                    AdminListMembership(bot_id=m.bot_id, role="admin" if m.role == "owner" else m.role)
                    for m in mem
                    if m.bot_id in live_bot_ids
                ],
                workspaces=wss,
            )
        )
    return AdminListResponse(
        admins=items,
        pending=PendingAdmins.list_pending(),
    )


# -------- update --------


@router.patch("/admins/{admin_id}", response_model=AdminUserModel)
@audited_change
async def update_admin(
    admin_id: str,
    payload: AdminUpdateRequest,
    admin: AdminUserModel = Depends(get_admin),
) -> AdminUserModel:
    require_superadmin(admin)
    target = AdminUsers.get_by_id(admin_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "admin_not_found"})
    if payload.is_superadmin is not None and payload.is_superadmin != target.is_superadmin:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "superadmin_is_bootstrap_only"},
        )

    # Last-superadmin protection: forbid clearing is_superadmin / deactivating
    # the only remaining active superadmin (including self-deactivation).
    if (payload.is_superadmin is False or payload.is_active is False) and target.is_superadmin and target.is_active:
        if AdminUsers.count_superadmins_active() <= 1:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "last_active_superadmin"},
            )

    before = {"is_active": target.is_active, "is_superadmin": target.is_superadmin}
    if payload.is_active is not None:
        AdminUsers.set_active(admin_id, payload.is_active)
    if payload.is_superadmin is not None:
        AdminUsers.set_superadmin(admin_id, payload.is_superadmin)
    revoked = 0
    if payload.is_active is False:
        # S20: invites they sent or were sent don't outlive their access.
        revoked = PendingAdmins.revoke_for_admin(admin_id, target.email, by_admin_id=admin.id)

    fresh = AdminUsers.get_by_id(admin_id)
    if fresh is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "admin_not_found"})
    log.info("admin.updated by=%s target=%s active=%s superadmin=%s",
             admin.id, admin_id, payload.is_active, payload.is_superadmin)
    audit(
        "admin.updated",
        admin_id=admin.id,
        target_type="admin",
        target_id=admin_id,
        payload={
            "is_active": payload.is_active,
            "is_superadmin": payload.is_superadmin,
            "invites_revoked": revoked,
            # Before/after of the fields that actually changed.
            "changed": {
                field: {"before": before[field], "after": getattr(fresh, field)}
                for field in before
                if before[field] != getattr(fresh, field)
            },
        },
    )
    return fresh


# -------- delete --------


@router.delete("/admins/{admin_id}", status_code=status.HTTP_204_NO_CONTENT)
@audited_change
async def delete_admin(
    admin_id: str,
    admin: AdminUserModel = Depends(get_admin),
) -> None:
    require_superadmin(admin)
    target = AdminUsers.get_by_id(admin_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "admin_not_found"})
    if target.is_superadmin and target.is_active and AdminUsers.count_superadmins_active() <= 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "last_active_superadmin"},
        )
    # Soft-delete: tombstone the row so audit_log.admin_id references stay
    # resolvable. Memberships cascade off the ``is_active=False`` set inside
    # ``soft_delete`` (live counts treat the admin as gone); the row itself
    # stays for forensic lookups via ``get_by_id_including_deleted``.
    if not AdminUsers.soft_delete(admin_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "admin_not_found"})
    # S20: invites they sent or were sent don't outlive their access.
    revoked = PendingAdmins.revoke_for_admin(admin_id, target.email, by_admin_id=admin.id)
    # Revoke memberships explicitly — they're decoupled from is_active and
    # would otherwise still grant access if the tombstone is ever cleared.
    from models.admin_bot_memberships import AdminBotMembership
    AdminBotMembership.delete().where(AdminBotMembership.admin == admin_id).execute()
    Workspaces.remove_all_for_admin(admin_id)
    log.info("admin.deleted by=%s target=%s", admin.id, admin_id)
    audit(
        "admin.deleted",
        admin_id=admin.id,
        target_type="admin",
        target_id=admin_id,
        payload={"email": target.email, "invites_revoked": revoked},
    )


# -------- pending invites --------


@router.get("/admins/pending", response_model=List[PendingAdminModel])
async def list_pending(admin: AdminUserModel = Depends(get_admin)) -> List[PendingAdminModel]:
    require_superadmin(admin)
    return PendingAdmins.list_pending()


@router.delete("/admins/pending/{email}", status_code=status.HTTP_204_NO_CONTENT)
@audited_change
async def revoke_pending(
    email: str,
    admin: AdminUserModel = Depends(get_admin),
) -> None:
    require_superadmin(admin)
    row = PendingAdmins.get_active_by_email(email)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "pending_not_found"})
    PendingAdmins.revoke(email)
    log.info("admin.pending.revoked by=%s pending=%s", admin.id, row.id)
    audit(
        "pending.revoked",
        admin_id=admin.id,
        target_type="pending_admin",
        payload={"email": email},
    )


# ---------------------------------------------------------------------------
# Cross-bot membership matrix.
#
# The bot-scoped routes in ``routes/admin_bots.py`` are owner-gated on a
# *single* bot. These admin-scoped routes give superadmins a workspace-wide
# view (and bulk-edit) of one admin's access. They share the last-owner
# protection from the bot-scoped routes — revoking an owner that would leave
# a bot ownerless returns 409 with details on which bot blocked the change.
# ---------------------------------------------------------------------------


class MembershipMatrixRow(BaseModel):
    bot_id: str
    bot_slug: str
    bot_name: str
    role: Optional[str] = None  # null when the admin has no membership on this bot


class MembershipMatrixResponse(BaseModel):
    admin: AdminUserModel
    rows: List[MembershipMatrixRow]


@router.get("/admins/{admin_id}/memberships", response_model=MembershipMatrixResponse)
async def get_admin_memberships(
    admin_id: str,
    admin: AdminUserModel = Depends(get_admin),
) -> MembershipMatrixResponse:
    """Return the full bot list with this admin's role on each (null when
    not a member). Always lists every active bot so the matrix UI doesn't
    need a second fetch to know what's available to grant.
    """
    require_superadmin(admin)
    target = AdminUsers.get_by_id(admin_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "admin_not_found"})
    existing = {m.bot_id: ("admin" if m.role == "owner" else m.role)
                for m in AdminBotMemberships.list_for_admin(admin_id)}
    rows: List[MembershipMatrixRow] = []
    for bot in Bots.list_active():
        rows.append(
            MembershipMatrixRow(
                bot_id=bot.id,
                bot_slug=bot.slug,
                bot_name=bot.name,
                role=existing.get(bot.id),
            )
        )
    return MembershipMatrixResponse(admin=target, rows=rows)


class MembershipAssignment(BaseModel):
    bot_slug: str
    role: Optional[str] = Field(default=None, description="Set to null to revoke.")


class BulkMembershipRequest(BaseModel):
    assignments: List[MembershipAssignment]


class BulkMembershipResult(BaseModel):
    bot_slug: str
    status: str  # "granted" | "updated" | "revoked" | "unchanged" | "error"
    detail: Optional[str] = None


class BulkMembershipResponse(BaseModel):
    results: List[BulkMembershipResult]


@router.post("/admins/{admin_id}/memberships", response_model=BulkMembershipResponse)
@audited_change
async def bulk_update_admin_memberships(
    admin_id: str,
    payload: BulkMembershipRequest,
    admin: AdminUserModel = Depends(get_admin),
) -> BulkMembershipResponse:
    """Apply a batch of grant / role-change / revoke operations to one admin.

    Atomicity: each assignment is processed independently so a single
    last-owner conflict on one bot doesn't undo grants to the others. The
    response surfaces per-row status so the UI can show a partial-success
    state instead of either-all-or-nothing.
    """
    require_superadmin(admin)
    target = AdminUsers.get_by_id(admin_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "admin_not_found"})
    results: List[BulkMembershipResult] = []
    # Before/after role per bot for the audit diff (C7).
    role_changes: dict[str, dict] = {}
    for assignment in payload.assignments:
        bot = Bots.get_by_slug(assignment.bot_slug)
        if bot is None or bot.is_deleted:
            results.append(
                BulkMembershipResult(
                    bot_slug=assignment.bot_slug, status="error", detail="bot_not_found",
                )
            )
            continue
        existing = AdminBotMemberships.get(admin_id, bot.id)
        desired_role = assignment.role
        role_changes[assignment.bot_slug] = {
            "from_role": existing.role if existing else None,
            "to_role": desired_role,
        }
        if desired_role is not None and desired_role not in GRANTABLE_ROLES:
            results.append(
                BulkMembershipResult(
                    bot_slug=assignment.bot_slug, status="error", detail="invalid_role",
                )
            )
            continue
        try:
            with DB.atomic():
                if desired_role is None:
                    if existing is None:
                        results.append(BulkMembershipResult(bot_slug=assignment.bot_slug, status="unchanged"))
                        continue
                    AdminBotMemberships.revoke(admin_id, bot.id)
                    results.append(BulkMembershipResult(bot_slug=assignment.bot_slug, status="revoked"))
                else:
                    if existing is None:
                        from services.auth.user_resolver import grant_bot_admin

                        grant_bot_admin(admin_id, bot, desired_role, created_by=admin.id)
                        results.append(BulkMembershipResult(bot_slug=assignment.bot_slug, status="granted"))
                    elif existing.role == desired_role:
                        results.append(BulkMembershipResult(bot_slug=assignment.bot_slug, status="unchanged"))
                    else:
                        AdminBotMemberships.update_role(admin_id, bot.id, desired_role)
                        results.append(BulkMembershipResult(bot_slug=assignment.bot_slug, status="updated"))
        except Exception as exc:
            log.exception("bulk membership write failed admin=%s bot=%s", admin_id, bot.id)
            results.append(
                BulkMembershipResult(
                    bot_slug=assignment.bot_slug,
                    status="error",
                    detail="internal_error",
                )
            )
    log.info("admin.memberships.bulk by=%s target=%s changes=%d", admin.id, admin_id, len(results))
    audit(
        "membership.bulk",
        admin_id=admin.id,
        target_type="admin",
        target_id=admin_id,
        payload={
            "results": [
                {"bot_slug": r.bot_slug, "status": r.status, "detail": r.detail,
                 **(role_changes.get(r.bot_slug, {}) if r.status in ("granted", "updated", "revoked") else {})}
                for r in results
            ],
        },
    )
    return BulkMembershipResponse(results=results)


# ---------------------------------------------------------------------------
# Invitations — tokenised accept/reject UX. Rules live in
# ``services/workspace_invites``; workspace-level invites are created via
# ``POST /workspaces/{ws}/invites`` (routes/workspaces.py), single-bot
# invites via ``POST /admins/invites`` below. Accept/reject/revoke here
# serve both.
# ---------------------------------------------------------------------------


class SpaceInviteRequest(BaseModel):
    """Invite one email as Bot Admin of one bot (the bot's Members panel).
    Same rules as ``POST /workspaces/{ws}/invites`` with ``role=bot_admin``."""

    email: EmailStr
    bot_slug: str = Field(min_length=1, max_length=64)
    role: str = Field(default="admin")

    @field_validator("role")
    @classmethod
    def _validate_role(cls, value: str) -> str:
        if value == "owner":  # retired; owner level is Workspace Admin now
            value = "admin"
        if value not in GRANTABLE_ROLES:
            raise ValueError(f"role must be one of {GRANTABLE_ROLES}")
        return value


class SpaceInviteResponse(PendingAdminModel):
    """The pending row (its token is never serialized) plus the bot. The
    link goes to the invitee by email only: anyone holding it could act
    on the invitation's behalf, so it isn't returned to the inviter."""

    bot_slug: Optional[str] = None
    bot_name: Optional[str] = None
    email_queued: bool = False


class InviteBot(BaseModel):
    slug: str
    name: str
    role: str


class InviteByTokenView(BaseModel):
    """Public-safe projection for the ``/accept-invite`` landing page."""

    token: str
    status: str
    kind: str
    email: EmailStr
    role: str
    # workspace_admin | bot_admin (workspace invites); null for old kinds
    invite_type: Optional[str] = None
    workspace_slug: Optional[str] = None
    workspace_name: Optional[str] = None
    bots: List[InviteBot] = []
    bot_slug: Optional[str] = None
    bot_name: Optional[str] = None
    is_superadmin: bool = False
    inviter_name: Optional[str] = None
    inviter_email: Optional[str] = None
    created_at: datetime
    expires_at: Optional[datetime] = None


class MyInviteView(InviteByTokenView):
    """Row for the in-app "My invites" list (the invitee's own; the token
    is what they accept or decline with)."""


class OutgoingInviteView(BaseModel):
    """An invitation as its senders see it: no token. Revoked by ``id``."""

    id: str
    email: EmailStr
    role: str
    invite_type: Optional[str] = None
    workspace_id: Optional[str] = None
    bots: List[InviteBot] = []
    created_at: datetime
    expires_at: Optional[datetime] = None


def _primary_assignment(p: PendingAdminModel) -> tuple[Optional[str], Optional[str]]:
    """``(bot_id, role)`` of the lead bot grant, for summaries."""
    if p.kind == KIND_WORKSPACE_INVITE and p.workspace_role == WS_ROLE_ADMIN:
        return None, "admin"
    if p.target_bot_id:
        for entry in p.bot_assignments:
            if entry.get("bot_id") == p.target_bot_id:
                return p.target_bot_id, entry.get("role", "viewer")
        return p.target_bot_id, "viewer"
    if p.bot_assignments:
        first = p.bot_assignments[0]
        return first.get("bot_id"), first.get("role", "viewer")
    return None, "admin"


def _bot_summary(bot_id: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    if not bot_id:
        return None, None
    bot = Bots.get_by_id(bot_id)
    if bot is None:
        return None, None
    return bot.slug, bot.name


def _invite_workspace_id(p: PendingAdminModel) -> Optional[str]:
    if p.target_workspace_id:
        return p.target_workspace_id
    bot = Bots.get_by_id(p.target_bot_id) if p.target_bot_id else None
    return bot.workspace_id if bot else None


def _invite_view(p: PendingAdminModel, token: Optional[str] = None) -> dict:
    bot_id, role = _primary_assignment(p)
    bot_slug, bot_name = _bot_summary(bot_id)
    inviter = AdminUsers.get_by_id(p.invited_by) if p.invited_by else None
    ws = Workspaces.get_including_deleted(_invite_workspace_id(p) or "")
    bots: List[InviteBot] = []
    for entry in p.bot_assignments or []:
        b = Bots.get_by_id(entry.get("bot_id") or "")
        if b is not None and not b.is_deleted:
            bots.append(InviteBot(slug=b.slug, name=b.name, role=entry.get("role") or "admin"))
    invite_type = None
    if p.kind == KIND_WORKSPACE_INVITE:
        invite_type = "workspace_admin" if p.workspace_role == WS_ROLE_ADMIN else "bot_admin"
    elif p.kind == KIND_SPACE_INVITE:
        invite_type = "bot_admin"
    return dict(
        token=p.token or token or "",
        status=p.status,
        kind=p.kind,
        email=p.email,
        role=role or "admin",
        invite_type=invite_type,
        workspace_slug=ws.slug if ws else None,
        workspace_name=ws.name if ws else None,
        bots=bots,
        bot_slug=bot_slug,
        bot_name=bot_name,
        is_superadmin=p.is_superadmin,
        inviter_name=inviter.name if inviter else None,
        # Same information the recipient already received by email.
        inviter_email=inviter.email if inviter else None,
        created_at=p.created_at,
        expires_at=p.expires_at,
    )


def _build_my_invite_view(p: PendingAdminModel) -> MyInviteView:
    return MyInviteView(**_invite_view(p))


@router.post(
    "/admins/invites",
    response_model=SpaceInviteResponse,
    status_code=status.HTTP_201_CREATED,
)
@audited_change
async def create_space_invite(
    payload: SpaceInviteRequest,
    admin: AdminUserModel = Depends(get_admin),
) -> SpaceInviteResponse:
    """Invite an email as Bot Admin (or viewer) of one bot.

    Authz: Workspace Admin of the bot's workspace, or the superadmin.
    Stored as a workspace invite (``role=member`` + this bot)."""
    from services.workspace_invites import InviteError, check_invite_authority, invite_one

    bot = Bots.get_by_slug(payload.bot_slug)
    if bot is None or bot.is_deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "bot_not_found"},
        )
    require_owner(admin, bot.id)
    hit("admin_invite", admin.id)
    ws = Workspaces.get(bot.workspace_id or "")
    if ws is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "workspace_not_found"})
    try:
        check_invite_authority(admin, ws, "bot_admin")
    except InviteError as e:
        raise deny(admin, e.code, bot.id, detail={"code": e.code})
    outcome = invite_one(inviter=admin, workspace=ws, email=str(payload.email), role="bot_admin",
                         grants=[{"bot_id": bot.id, "role": payload.role}])
    if outcome.status == "is_superadmin":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "is_superadmin"})
    if outcome.status == "already_invited":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "invite_already_pending"})
    if outcome.status == "already_member":
        existing = AdminUsers.get_by_email(str(payload.email))
        m = AdminBotMemberships.get(existing.id, bot.id) if existing else None
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "already_member", "role": m.role if m else "admin"},
        )
    pending = outcome.pending
    return SpaceInviteResponse(
        **pending.model_dump(),
        bot_slug=bot.slug,
        bot_name=bot.name,
        email_queued=outcome.email_queued,
    )


@router.get("/admins/invites/mine", response_model=List[MyInviteView])
async def list_my_invites(
    admin: AdminUserModel = Depends(get_admin),
) -> List[MyInviteView]:
    """All pending invites visible to the signed-in admin (matched by
    email, case-insensitive). Powers the post-login picker and the
    in-app My invites tab."""
    rows = PendingAdmins.list_pending_for_email(admin.email)
    return [_build_my_invite_view(p) for p in rows if p.token]


@router.get("/admins/invites/by-token/{token}", response_model=InviteByTokenView)
async def get_invite_by_token(token: str) -> InviteByTokenView:
    """Render-time fetch for the public ``/accept-invite`` landing page.

    Token-only (no admin dep) so the user can see the workspace and
    inviter before signing in. 404 for unknown tokens; terminal states
    come back in ``status`` so the UI can show a tailored message.
    """
    row = PendingAdmins.get_by_token(token)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "invite_not_found"},
        )
    return InviteByTokenView(**_invite_view(row, token))


class AcceptInviteResponse(BaseModel):
    token: str
    status: str
    bot_slug: Optional[str] = None
    workspace_slug: Optional[str] = None


def _row_expired(row: PendingAdminModel) -> bool:
    if row.expires_at is None:
        return False
    try:
        from datetime import datetime as _dt, timezone as _tz

        expires_at = row.expires_at
        if expires_at.tzinfo is not None:
            expires_at = expires_at.astimezone(_tz.utc).replace(tzinfo=None)
        return expires_at < _dt.utcnow()
    except Exception:
        return False


@router.post("/admins/invites/{token}/accept", response_model=AcceptInviteResponse)
@audited_change
async def accept_invite(
    token: str,
    admin: AdminUserModel = Depends(get_admin),
) -> AcceptInviteResponse:
    row = PendingAdmins.get_by_token(token)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "invite_not_found"},
        )
    if row.email.lower() != admin.email.lower():
        log.warning(
            "invite.accept email mismatch admin=%s invite_id=%s",
            admin.id, row.id,
        )
        raise deny(admin, "invite_email_mismatch", detail={"code": "invite_email_mismatch"},
                   invite_id=row.id)
    if row.status != STATUS_PENDING:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={"code": f"invite_already_{row.status}"},
        )
    if _row_expired(row):
        # Promote to expired so subsequent reads see the terminal state.
        PendingAdmins.mark_revoked(row.id, admin.id)
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={"code": "invite_expired"},
        )

    from services.auth.user_resolver import (
        _apply_pending_assignments,
        apply_workspace_invite,
        invite_authority_problem,
    )

    problem = invite_authority_problem(row)
    if problem:
        # S20: the inviter no longer holds the authority the invite grants.
        PendingAdmins.mark_revoked(row.id, admin.id)
        audit("invite.revoked", admin_id=admin.id, target_type="pending_admin", target_id=row.id,
              payload={"reason": problem})
        raise HTTPException(status_code=status.HTTP_410_GONE, detail={"code": "invite_revoked"})

    with DB.atomic():
        if row.kind == KIND_WORKSPACE_INVITE:
            apply_workspace_invite(admin.id, row)
        else:
            _apply_pending_assignments(admin.id, row.bot_assignments)
        PendingAdmins.mark_accepted(row.id, admin.id)

    bot_id, role = _primary_assignment(row)
    bot_slug, _name = _bot_summary(bot_id)
    ws = Workspaces.get(_invite_workspace_id(row) or "")
    log.info("invite.accept by=%s invite_id=%s workspace=%s bot=%s",
             admin.id, row.id, ws.id if ws else None, bot_id)
    audit(
        "invite.accepted",
        admin_id=admin.id,
        bot_id=bot_id,
        target_type="pending_admin",
        target_id=row.id,
        payload={"role": role, "bot_slug": bot_slug, "workspace_id": ws.id if ws else None,
                 "workspace_role": row.workspace_role},
    )
    return AcceptInviteResponse(token=token, status=STATUS_ACCEPTED, bot_slug=bot_slug,
                                workspace_slug=ws.slug if ws else None)


@router.post("/admins/invites/{token}/reject", status_code=status.HTTP_204_NO_CONTENT)
@audited_change
async def reject_invite(
    token: str,
    admin: AdminUserModel = Depends(get_admin),
) -> None:
    row = PendingAdmins.get_by_token(token)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "invite_not_found"},
        )
    if row.email.lower() != admin.email.lower():
        raise deny(admin, "invite_email_mismatch", detail={"code": "invite_email_mismatch"},
                   invite_id=row.id)
    if row.status != STATUS_PENDING:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={"code": f"invite_already_{row.status}"},
        )
    PendingAdmins.mark_rejected(row.id, admin.id)
    bot_id, _ = _primary_assignment(row)
    log.info("invite.reject by=%s invite_id=%s bot=%s", admin.id, row.id, bot_id)
    audit(
        "invite.rejected",
        admin_id=admin.id,
        bot_id=bot_id,
        target_type="pending_admin",
        target_id=row.id,
        payload={},
    )


def can_manage_invite(admin: AdminUserModel, row: PendingAdminModel) -> bool:
    """Superadmin, the inviter, or a Workspace Admin of the invite's
    workspace (and only for Bot Admin invites, which they could send)."""
    from services.authz import is_workspace_admin

    if admin.is_superadmin or row.invited_by == admin.id:
        return True
    if row.workspace_role == WS_ROLE_ADMIN:
        return False
    return is_workspace_admin(admin, _invite_workspace_id(row))


@router.delete("/admins/invites/{invite_id}", status_code=status.HTTP_204_NO_CONTENT)
@audited_change
def revoke_invite(
    invite_id: str,
    admin: AdminUserModel = Depends(get_admin),
) -> None:
    """Soft revoke by invite id — the row stays for audit; its link
    returns 410 on the next click. Senders never see the token, so they
    can't revoke (or use) an invitation by it."""
    row = PendingAdmins.get_by_id(invite_id)
    if row is None or row.kind not in (KIND_SPACE_INVITE, KIND_WORKSPACE_INVITE):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "invite_not_found"},
        )
    if row.status != STATUS_PENDING:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail={"code": f"invite_already_{row.status}"},
        )
    bot_id = row.target_bot_id
    if not can_manage_invite(admin, row):
        raise deny(admin, "invite_revoke_not_authorized", bot_id,
                   detail={"code": "invite_revoke_not_authorized"}, invite_id=row.id)
    PendingAdmins.mark_revoked(row.id, admin.id)
    log.info("invite.revoke by=%s invite_id=%s bot=%s", admin.id, row.id, bot_id)
    audit(
        "invite.revoked",
        admin_id=admin.id,
        bot_id=bot_id,
        target_type="pending_admin",
        target_id=row.id,
        payload={"email": row.email, "workspace_id": row.target_workspace_id},
    )
    from services.auth.email_codes import remove_orphan_signup_credential

    remove_orphan_signup_credential(row.email, reason="invite_revoked")


def _outgoing_view(p: PendingAdminModel) -> OutgoingInviteView:
    v = _invite_view(p)
    return OutgoingInviteView(id=p.id, email=p.email, role=v["role"], invite_type=v["invite_type"],
                              workspace_id=_invite_workspace_id(p), bots=v["bots"],
                              created_at=p.created_at, expires_at=p.expires_at)


@router.get("/admins/invites/for-bot/{bot_slug}", response_model=List[OutgoingInviteView])
async def list_invites_for_bot(
    bot_slug: str,
    admin: AdminUserModel = Depends(get_admin),
) -> List[OutgoingInviteView]:
    """Pending invites that grant this bot, for the bot Members panel.
    Workspace Admins and the superadmin only; no tokens."""
    bot = Bots.get_by_slug(bot_slug)
    if bot is None or bot.is_deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "bot_not_found"},
        )
    require_owner(admin, bot.id)
    rows = [
        p
        for p in PendingAdmins.list_pending()
        if p.kind in (KIND_SPACE_INVITE, KIND_WORKSPACE_INVITE)
        and (p.target_bot_id == bot.id
             or any(e.get("bot_id") == bot.id for e in p.bot_assignments or []))
    ]
    return [_outgoing_view(p) for p in rows]
