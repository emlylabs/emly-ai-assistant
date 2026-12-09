"""Workspaces and workspace memberships.

A workspace groups bots and bot templates. Access (see ``services/authz``):

* the single superadmin reaches every workspace;
* ``workspace_membership.role == 'admin'`` — Workspace Admin: everything
  inside that workspace;
* ``workspace_membership.role == 'member'`` — Bot Admin: only the bots
  granted in ``admin_bot_membership``.

Invariant kept by ``remove_member``: a bot membership only exists while
the admin is a member of that bot's workspace.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import List, Optional

from peewee import CharField, DateTimeField, DoesNotExist, ForeignKeyField, IntegrityError, Model
from playhouse.shortcuts import model_to_dict
from pydantic import BaseModel

from db.db import DB
from models.admin_users import AdminUser

log = logging.getLogger(__name__)

DEFAULT_WORKSPACE_ID = "ws-default"

WS_ROLE_ADMIN = "admin"
WS_ROLE_MEMBER = "member"
WORKSPACE_ROLES = (WS_ROLE_ADMIN, WS_ROLE_MEMBER)


class Workspace(Model):
    id = CharField(max_length=64, primary_key=True)
    slug = CharField(max_length=64, unique=True)
    name = CharField(max_length=255)
    created_by = CharField(max_length=64, null=True)
    created_at = DateTimeField()
    updated_at = DateTimeField()
    deleted_at = DateTimeField(null=True)

    class Meta:
        database = DB
        table_name = "workspace"


class WorkspaceMembership(Model):
    id = CharField(max_length=64, primary_key=True)
    admin = ForeignKeyField(AdminUser, field="id", column_name="admin_id", on_delete="CASCADE")
    workspace = ForeignKeyField(Workspace, field="id", column_name="workspace_id", on_delete="CASCADE")
    role = CharField(max_length=32)
    created_by = CharField(max_length=64, null=True)
    created_at = DateTimeField()
    updated_at = DateTimeField()

    class Meta:
        database = DB
        table_name = "workspace_membership"
        indexes = ((("admin", "workspace"), True),)


class WorkspaceModel(BaseModel):
    id: str
    slug: str
    name: str
    created_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    deleted_at: Optional[datetime] = None


class WorkspaceMembershipModel(BaseModel):
    id: str
    admin_id: str
    workspace_id: str
    role: str
    created_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime


def _ws(row: Workspace) -> WorkspaceModel:
    return WorkspaceModel(**model_to_dict(row))


def _mbr(row: WorkspaceMembership) -> WorkspaceMembershipModel:
    data = model_to_dict(row, recurse=False)
    return WorkspaceMembershipModel(
        id=data["id"],
        admin_id=data["admin"],
        workspace_id=data["workspace"],
        role=data["role"],
        created_by=data.get("created_by"),
        created_at=data["created_at"],
        updated_at=data["updated_at"],
    )


class WorkspacesTable:
    def __init__(self, db):
        self.db = db
        self.db.create_tables([Workspace, WorkspaceMembership])

    # ---- workspaces ----

    def create(self, *, slug: str, name: str, created_by: Optional[str] = None,
               id: Optional[str] = None) -> WorkspaceModel:
        now = datetime.utcnow()
        ws_id = id or f"ws-{uuid.uuid4()}"
        Workspace.create(id=ws_id, slug=slug, name=name, created_by=created_by,
                         created_at=now, updated_at=now)
        return self.get(ws_id)  # type: ignore[return-value]

    def ensure_default(self) -> WorkspaceModel:
        """The Default workspace (created by migration 016_workspaces). Recreated if a
        test or an operator removed it, since ``Bots.insert`` falls back to it."""
        found = self.get(DEFAULT_WORKSPACE_ID)
        if found is not None:
            return found
        try:
            with self.db.atomic():  # savepoint: a lost race mustn't abort the caller's transaction
                return self.create(id=DEFAULT_WORKSPACE_ID, slug="default", name="Default")
        except IntegrityError:
            return self.get_including_deleted(DEFAULT_WORKSPACE_ID)  # type: ignore[return-value]

    def get(self, ws_id: str) -> Optional[WorkspaceModel]:
        try:
            return _ws(Workspace.get((Workspace.id == ws_id) & Workspace.deleted_at.is_null()))
        except DoesNotExist:
            return None

    def get_including_deleted(self, ws_id: str) -> Optional[WorkspaceModel]:
        try:
            return _ws(Workspace.get(Workspace.id == ws_id))
        except DoesNotExist:
            return None

    def get_by_slug(self, slug: str) -> Optional[WorkspaceModel]:
        try:
            return _ws(Workspace.get((Workspace.slug == slug) & Workspace.deleted_at.is_null()))
        except DoesNotExist:
            return None

    def slug_taken(self, slug: str) -> bool:
        """Deleted workspaces keep their slug reserved."""
        return Workspace.select().where(Workspace.slug == slug).exists()

    def resolve(self, ref: str) -> Optional[WorkspaceModel]:
        """Look up by id, then slug."""
        return self.get(ref) or self.get_by_slug(ref)

    def list(self) -> List[WorkspaceModel]:
        rows = Workspace.select().where(Workspace.deleted_at.is_null()).order_by(Workspace.created_at)
        return [_ws(r) for r in rows]

    def rename(self, ws_id: str, name: str) -> bool:
        return Workspace.update(name=name, updated_at=datetime.utcnow()).where(
            Workspace.id == ws_id).execute() > 0

    def lock_live(self, ws_id: str) -> bool:
        """Lock the workspace row for the rest of the current transaction
        and say whether it is live. A no-op UPDATE takes the lock on both
        Postgres (row lock) and SQLite (write lock), which ``FOR UPDATE``
        can't. Bot creation and workspace deletion both call this first,
        so neither can act on a stale view of the other."""
        return Workspace.update(updated_at=Workspace.updated_at).where(
            (Workspace.id == ws_id) & Workspace.deleted_at.is_null()).execute() > 0

    def soft_delete(self, ws_id: str) -> bool:
        """Mark deleted, and drop its memberships and every bot grant on
        its bots (soft-deleted ones included, so nothing comes back if one
        is restored by mistake)."""
        from models.admin_bot_memberships import AdminBotMembership
        from models.bots import Bot

        with self.db.atomic():
            rows = Workspace.update(deleted_at=datetime.utcnow(), updated_at=datetime.utcnow()).where(
                (Workspace.id == ws_id) & Workspace.deleted_at.is_null()).execute()
            if rows:
                WorkspaceMembership.delete().where(WorkspaceMembership.workspace == ws_id).execute()
                bot_ids = [b.id for b in Bot.select(Bot.id).where(Bot.workspace_id == ws_id)]
                if bot_ids:
                    AdminBotMembership.delete().where(AdminBotMembership.bot.in_(bot_ids)).execute()
        return rows > 0

    # ---- memberships ----

    def get_membership(self, admin_id: str, ws_id: str) -> Optional[WorkspaceMembershipModel]:
        try:
            return _mbr(WorkspaceMembership.get(
                (WorkspaceMembership.admin == admin_id) & (WorkspaceMembership.workspace == ws_id)))
        except DoesNotExist:
            return None

    def list_for_admin(self, admin_id: str) -> List[WorkspaceMembershipModel]:
        rows = (WorkspaceMembership.select()
                .join(Workspace, on=(WorkspaceMembership.workspace == Workspace.id))
                .where((WorkspaceMembership.admin == admin_id) & Workspace.deleted_at.is_null()))
        return [_mbr(r) for r in rows]

    def list_members(self, ws_id: str) -> List[WorkspaceMembershipModel]:
        rows = (WorkspaceMembership.select()
                .where(WorkspaceMembership.workspace == ws_id)
                .order_by(WorkspaceMembership.created_at))
        return [_mbr(r) for r in rows]

    def add_member(self, admin_id: str, ws_id: str, role: str, *,
                   created_by: Optional[str] = None) -> WorkspaceMembershipModel:
        """Insert, or raise an existing ``member`` to ``admin``. Never
        demotes: an existing admin invited as a Bot Admin stays an admin."""
        if role not in WORKSPACE_ROLES:
            raise ValueError(f"unknown workspace role: {role}")
        existing = self.get_membership(admin_id, ws_id)
        if existing is not None:
            if existing.role != role and role == WS_ROLE_ADMIN:
                self.set_role(admin_id, ws_id, role)
                return self.get_membership(admin_id, ws_id)  # type: ignore[return-value]
            return existing
        now = datetime.utcnow()
        try:
            # Savepoint: on Postgres a failed INSERT aborts the enclosing
            # transaction unless it is rolled back to a savepoint.
            with self.db.atomic():
                WorkspaceMembership.create(id=f"wsm-{uuid.uuid4()}", admin=admin_id, workspace=ws_id,
                                           role=role, created_by=created_by,
                                           created_at=now, updated_at=now)
        except IntegrityError:
            existing = self.get_membership(admin_id, ws_id)  # lost a race; the row exists
            if existing is not None and existing.role != role and role == WS_ROLE_ADMIN:
                self.set_role(admin_id, ws_id, role)
        return self.get_membership(admin_id, ws_id)  # type: ignore[return-value]

    def set_role(self, admin_id: str, ws_id: str, role: str) -> bool:
        if role not in WORKSPACE_ROLES:
            raise ValueError(f"unknown workspace role: {role}")
        return WorkspaceMembership.update(role=role, updated_at=datetime.utcnow()).where(
            (WorkspaceMembership.admin == admin_id) & (WorkspaceMembership.workspace == ws_id)
        ).execute() > 0

    def remove_member(self, admin_id: str, ws_id: str) -> bool:
        """Remove the membership and the admin's bot grants in this workspace."""
        from models.admin_bot_memberships import AdminBotMembership
        from models.bots import Bot

        with self.db.atomic():
            bot_ids = [b.id for b in Bot.select(Bot.id).where(Bot.workspace_id == ws_id)]
            if bot_ids:
                AdminBotMembership.delete().where(
                    (AdminBotMembership.admin == admin_id) & AdminBotMembership.bot.in_(bot_ids)
                ).execute()
            rows = WorkspaceMembership.delete().where(
                (WorkspaceMembership.admin == admin_id) & (WorkspaceMembership.workspace == ws_id)
            ).execute()
        return rows > 0

    def remove_all_for_admin(self, admin_id: str) -> int:
        return WorkspaceMembership.delete().where(WorkspaceMembership.admin == admin_id).execute()

    def count_admins(self, ws_id: str) -> int:
        return WorkspaceMembership.select().where(
            (WorkspaceMembership.workspace == ws_id) & (WorkspaceMembership.role == WS_ROLE_ADMIN)
        ).count()


Workspaces = WorkspacesTable(DB)
