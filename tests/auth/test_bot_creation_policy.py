"""C2: who may create bots — the superadmin anywhere, a Workspace Admin in
their own workspace. Bot Admins and viewers never create bots."""

from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def app_with(isolated_db):
    from models.admin_users import AdminUserModel
    from routes import admin_bots, auth as auth_routes
    from services.auth.dependencies import get_admin

    app = FastAPI()
    app.include_router(admin_bots.router, prefix="/api/admin")
    app.include_router(auth_routes.router, prefix="/api/admin")
    state: dict = {}
    app.dependency_overrides[get_admin] = lambda: state["admin"]

    def as_admin(admin: AdminUserModel) -> TestClient:
        state["admin"] = admin
        return TestClient(app)

    return as_admin


def _admin(superadmin=False):
    from models.admin_users import AdminUsers

    return AdminUsers.insert(id=f"adm-{uuid.uuid4().hex[:6]}", email=f"{uuid.uuid4().hex[:6]}@x.example",
                             is_active=True, is_superadmin=superadmin)


def _workspace():
    from models.workspaces import Workspaces

    return Workspaces.create(slug=f"ws-{uuid.uuid4().hex[:6]}", name="WS")


def _member(admin, role, ws):
    from models.bots import Bots
    from services.auth.user_resolver import grant_bot_admin

    bot = Bots.insert(id=f"bot-{uuid.uuid4().hex[:8]}", slug=f"m-{uuid.uuid4().hex[:6]}", name="M",
                      workspace_id=ws.id)
    grant_bot_admin(admin.id, bot, role)
    return bot


def _create(client, ws) -> int:
    slug = f"new-{uuid.uuid4().hex[:6]}"
    return client.post("/api/admin/bots", json={"slug": slug, "name": "New", "workspace_id": ws.id}).status_code


# who: superadmin | workspace_admin | bot_admin | viewer | none
CASES = {"superadmin": True, "workspace_admin": True, "bot_admin": False, "viewer": False, "none": False}


@pytest.mark.parametrize("who", list(CASES))
def test_bot_creation(app_with, who):
    from models.workspaces import WS_ROLE_ADMIN, Workspaces

    ws = _workspace()
    admin = _admin(superadmin=(who == "superadmin"))
    if who == "workspace_admin":
        Workspaces.add_member(admin.id, ws.id, WS_ROLE_ADMIN)
    elif who == "bot_admin":
        _member(admin, "admin", ws)
    elif who == "viewer":
        _member(admin, "viewer", ws)
    client = app_with(admin)
    allowed = CASES[who]
    status = _create(client, ws)
    assert status == (201 if allowed else 403), status
    assert client.get("/api/admin/auth/me").json()["can_create_bots"] is allowed


def test_workspace_admin_cannot_create_in_another_workspace(app_with):
    from models.workspaces import WS_ROLE_ADMIN, Workspaces

    mine, other = _workspace(), _workspace()
    admin = _admin()
    Workspaces.add_member(admin.id, mine.id, WS_ROLE_ADMIN)
    client = app_with(admin)
    assert _create(client, mine) == 201
    r = client.post("/api/admin/bots", json={"slug": f"x-{uuid.uuid4().hex[:6]}", "name": "X", "workspace_id": other.id})
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "bot_creation_not_allowed"


def test_created_bot_lands_in_the_workspace(app_with):
    from models.bots import Bots

    ws = _workspace()
    client = app_with(_admin(superadmin=True))
    slug = f"in-ws-{uuid.uuid4().hex[:6]}"
    r = client.post("/api/admin/bots", json={"slug": slug, "name": "In", "workspace_id": ws.slug})
    assert r.status_code == 201, r.text
    assert r.json()["workspace_id"] == ws.id
    assert Bots.get_by_slug(slug).workspace_id == ws.id
    listed = client.get("/api/admin/bots", params={"workspace_id": ws.id}).json()
    assert [b["slug"] for b in listed] == [slug]


def test_duplicate_is_also_gated(app_with):
    ws = _workspace()
    viewer = _admin()
    src = _member(viewer, "viewer", ws)
    r = app_with(viewer).post("/api/admin/bots",
                              json={"slug": f"dup-{uuid.uuid4().hex[:6]}", "name": "D", "source_bot_id": src.id, "workspace_id": ws.id})
    assert r.status_code == 403
