"""Workspaces, roles and invitations (docs/plans/workspaces-and-roles.md).

Roles: the single superadmin; Workspace Admin (``workspace_membership``
role ``admin``); Bot Admin (``member`` + bot grants). Who may invite whom:
superadmin → Workspace Admin or Bot Admin; Workspace Admin → Bot Admin in
their own workspace; Bot Admin → nobody.
"""
from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _u(p: str) -> str:
    return f"{p}-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def world(isolated_db, monkeypatch):
    """Workspaces A and B. A has bots a1, a2; B has b1.

    * ``root`` — superadmin
    * ``wa`` — Workspace Admin of A
    * ``ba`` — Bot Admin of a1
    * ``mixed`` — Workspace Admin of A and Bot Admin of b1
    * ``stranger`` — no access
    """
    from models.admin_users import AdminUsers
    from models.bots import Bots
    from models.workspaces import WS_ROLE_ADMIN, Workspaces
    from routes import admin_admins, admin_bots, auth as auth_routes, workspaces
    from services import workspace_invites
    from services.auth.dependencies import get_admin
    from services.auth.user_resolver import grant_bot_admin

    monkeypatch.setattr(workspace_invites, "send_invite_email", lambda *a, **kw: False)

    def admin(superadmin=False):
        return AdminUsers.insert(id=_u("adm"), email=f"{_u('u')}@x.example", is_active=True,
                                 is_superadmin=superadmin)

    A = Workspaces.create(slug=_u("a"), name="A")
    B = Workspaces.create(slug=_u("b"), name="B")
    a1 = Bots.insert(id=_u("bot"), slug=_u("a1"), name="A1", workspace_id=A.id)
    a2 = Bots.insert(id=_u("bot"), slug=_u("a2"), name="A2", workspace_id=A.id)
    b1 = Bots.insert(id=_u("bot"), slug=_u("b1"), name="B1", workspace_id=B.id)

    root, wa, ba, mixed, stranger = admin(True), admin(), admin(), admin(), admin()
    Workspaces.add_member(wa.id, A.id, WS_ROLE_ADMIN)
    grant_bot_admin(ba.id, a1, "admin")
    Workspaces.add_member(mixed.id, A.id, WS_ROLE_ADMIN)
    grant_bot_admin(mixed.id, b1, "admin")

    app = FastAPI()
    for r in (admin_admins, admin_bots, auth_routes, workspaces):
        app.include_router(r.router, prefix="/api/admin")
    current = {}
    app.dependency_overrides[get_admin] = lambda: current["admin"]
    client = TestClient(app)

    def as_(a):
        current["admin"] = a
        return client

    return dict(A=A, B=B, a1=a1, a2=a2, b1=b1, root=root, wa=wa, ba=ba, mixed=mixed,
                stranger=stranger, as_=as_, admin=admin)


# ------------------------------------------------------------------ visibility


def test_workspace_visibility(world):
    w = world

    def slugs(who):
        return {x["slug"] for x in w["as_"](w[who]).get("/api/admin/workspaces").json()}

    assert {w["A"].slug, w["B"].slug} <= slugs("root")
    assert slugs("wa") == {w["A"].slug}
    assert slugs("ba") == {w["A"].slug}
    assert slugs("mixed") == {w["A"].slug, w["B"].slug}
    assert slugs("stranger") == set()


def test_bot_visibility_per_workspace(world):
    w = world

    def bots(who, ws):
        r = w["as_"](w[who]).get("/api/admin/bots", params={"workspace_id": w[ws].id})
        return {b["slug"] for b in r.json()}

    assert bots("wa", "A") == {w["a1"].slug, w["a2"].slug}
    assert bots("wa", "B") == set()
    assert bots("ba", "A") == {w["a1"].slug}  # only their bot
    assert bots("mixed", "A") == {w["a1"].slug, w["a2"].slug}
    assert bots("mixed", "B") == {w["b1"].slug}
    assert bots("root", "B") == {w["b1"].slug}


def test_me_reports_role_per_workspace(world):
    w = world
    me = w["as_"](w["mixed"]).get("/api/admin/auth/me").json()
    roles = {x["slug"]: x["role"] for x in me["workspaces"]}
    assert roles == {w["A"].slug: "admin", w["B"].slug: "member"}
    assert me["can_create_bots"] is True


@pytest.mark.parametrize("who,bot,read,write,owner", [
    ("root", "a1", 200, 200, 200),
    ("wa", "a1", 200, 200, 200),
    ("wa", "b1", 403, 403, 403),
    ("ba", "a1", 200, 200, 403),
    ("ba", "a2", 403, 403, 403),
    ("mixed", "b1", 200, 200, 403),  # Bot Admin in B, despite admin of A
    ("stranger", "a1", 403, 403, 403),
])
def test_bot_access_matrix(world, who, bot, read, write, owner):
    w = world
    c = w["as_"](w[who])
    slug = w[bot].slug
    assert c.get(f"/api/admin/bots/{slug}").status_code == read
    assert c.patch(f"/api/admin/bots/{slug}", json={"tags": ["t"]}).status_code == write
    # Owner level: managing the bot's members.
    assert c.get(f"/api/admin/bots/{slug}/admins").status_code == read
    r = c.post(f"/api/admin/bots/{slug}/admins", json={"admin_id": w["stranger"].id, "role": "viewer"})
    assert (r.status_code == 403) is (owner == 403)


def test_bot_admin_cannot_create_bots(world):
    w = world
    r = w["as_"](w["ba"]).post("/api/admin/bots",
                               json={"slug": _u("n"), "name": "N", "workspace_id": w["A"].id})
    assert r.status_code == 403


# ------------------------------------------------------------------ invitations


def _invite(w, who, ws="A", role="bot_admin", bots=None, emails=None):
    return w["as_"](w[who]).post(f"/api/admin/workspaces/{w[ws].id}/invites", json={
        "emails": emails or [f"{_u('new')}@x.example"],
        "role": role,
        "bots": [{"bot": w[b].slug} for b in (bots if bots is not None else ["a1"])],
    })


@pytest.mark.parametrize("who,role,expected", [
    ("root", "admin", 201),
    ("root", "bot_admin", 201),
    ("wa", "bot_admin", 201),
    ("wa", "admin", 403),       # only the superadmin invites Workspace Admins
    ("ba", "bot_admin", 403),   # Bot Admins don't invite
    ("stranger", "bot_admin", 403),
])
def test_invite_matrix(world, who, role, expected):
    r = _invite(world, who, role=role, bots=[] if role == "admin" else ["a1"])
    assert r.status_code == expected, r.text
    if expected == 201:
        assert r.json()["results"][0]["status"] == "invited"


def test_workspace_admin_cannot_invite_into_another_workspace(world):
    assert _invite(world, "wa", ws="B", bots=["b1"]).status_code == 403


def test_bot_admin_invite_needs_bots_of_that_workspace(world):
    r = _invite(world, "wa", bots=["b1"])
    assert r.status_code == 400 and r.json()["detail"]["code"] == "invalid_bot"
    r = _invite(world, "wa", bots=[])
    assert r.status_code == 400 and r.json()["detail"]["code"] == "bot_required"


def test_bulk_invite_reports_per_email(world, monkeypatch):
    monkeypatch.setenv("AUTH_BOOTSTRAP_SUPERADMIN_EMAIL", world["root"].email)
    good, bad = f"{_u('g')}@x.example", "not-an-email"
    r = _invite(world, "root", emails=[good, bad, world["root"].email, world["ba"].email])
    assert r.status_code == 201
    statuses = {x["email"]: x["status"] for x in r.json()["results"]}
    assert statuses == {good: "invited", bad: "invalid", world["root"].email: "is_superadmin",
                        world["ba"].email: "already_member"}


def test_reinvite_updates_the_pending_invite(world):
    from models.pending_admins import PendingAdmins

    email = f"{_u('re')}@x.example"
    assert _invite(world, "wa", emails=[email], bots=["a1"]).json()["results"][0]["status"] == "invited"
    assert _invite(world, "wa", emails=[email], bots=["a2"]).json()["results"][0]["status"] == "updated"
    (row,) = PendingAdmins.list_pending_for_email(email)
    assert [e["bot_id"] for e in row.bot_assignments] == [world["a2"].id]


def _accept_as(w, email, token):
    from models.admin_users import AdminUsers

    person = AdminUsers.get_by_email(email) or AdminUsers.insert(id=_u("adm"), email=email, is_active=True)
    return w["as_"](person).post(f"/api/admin/admins/invites/{token}/accept"), person


def _token(email):
    from models.pending_admins import PendingAdmins

    (row,) = PendingAdmins.list_pending_for_email(email)
    return row.token


def test_accepting_bot_admin_invite(world):
    from models.admin_bot_memberships import AdminBotMemberships
    from models.workspaces import Workspaces

    email = f"{_u('acc')}@x.example"
    _invite(world, "wa", emails=[email], bots=["a1", "a2"])
    r, person = _accept_as(world, email, _token(email))
    assert r.status_code == 200, r.text
    assert r.json()["workspace_slug"] == world["A"].slug
    assert Workspaces.get_membership(person.id, world["A"].id).role == "member"
    assert AdminBotMemberships.get(person.id, world["a1"].id).role == "admin"
    assert AdminBotMemberships.get(person.id, world["a2"].id).role == "admin"


def test_accepting_workspace_admin_invite(world):
    from models.workspaces import Workspaces

    email = f"{_u('wsa')}@x.example"
    _invite(world, "root", ws="B", role="admin", bots=[], emails=[email])
    r, person = _accept_as(world, email, _token(email))
    assert r.status_code == 200
    assert Workspaces.get_membership(person.id, world["B"].id).role == "admin"


def test_same_person_different_roles_in_two_workspaces(world):
    from services.authz import workspace_role

    email = f"{_u('two')}@x.example"
    _invite(world, "root", ws="A", role="admin", bots=[], emails=[email])
    _accept_as(world, email, _token(email))
    _invite(world, "root", ws="B", bots=["b1"], emails=[email])
    _, person = _accept_as(world, email, _token(email))
    assert workspace_role(person, world["A"].id) == "admin"
    assert workspace_role(person, world["B"].id) == "member"


def test_invite_voided_when_inviter_loses_workspace_admin(world):
    from models.workspaces import Workspaces

    email = f"{_u('void')}@x.example"
    _invite(world, "wa", emails=[email])
    Workspaces.remove_member(world["wa"].id, world["A"].id)
    r, _ = _accept_as(world, email, _token(email))
    assert r.status_code == 410


def test_invite_voided_when_all_its_bots_are_deleted(world):
    from models.bots import Bots

    email = f"{_u('gone')}@x.example"
    _invite(world, "wa", emails=[email], bots=["a2"])
    Bots.soft_delete(world["a2"].id)
    r, _ = _accept_as(world, email, _token(email))
    assert r.status_code == 410


# ------------------------------------------------------------------ members


def test_members_listing_is_for_workspace_admins(world):
    w = world
    r = w["as_"](w["wa"]).get(f"/api/admin/workspaces/{w['A'].id}/members")
    assert r.status_code == 200
    members = {m["email"]: m for m in r.json()["members"]}
    assert members[w["wa"].email]["role"] == "admin"
    assert [b["slug"] for b in members[w["ba"].email]["bots"]] == [w["a1"].slug]
    assert w["as_"](w["ba"]).get(f"/api/admin/workspaces/{w['A'].id}/members").status_code == 403


def test_workspace_admin_sets_bot_grants_but_not_roles(world):
    from models.admin_bot_memberships import AdminBotMemberships

    w = world
    c = w["as_"](w["wa"])
    url = f"/api/admin/workspaces/{w['A'].id}/members/{w['ba'].id}"
    r = c.patch(url, json={"bots": [{"bot": w["a2"].slug}]})
    assert r.status_code == 200, r.text
    assert AdminBotMemberships.get(w["ba"].id, w["a1"].id) is None
    assert AdminBotMemberships.get(w["ba"].id, w["a2"].id).role == "admin"
    assert c.patch(url, json={"bots": [{"bot": w["b1"].slug}]}).status_code == 400
    assert c.patch(url, json={"role": "admin"}).status_code == 403
    assert w["as_"](w["root"]).patch(url, json={"role": "admin"}).json()["role"] == "admin"


def test_removing_a_member_drops_only_that_workspace(world):
    from models.admin_bot_memberships import AdminBotMemberships
    from models.workspaces import Workspaces

    w = world
    # mixed: admin of A, Bot Admin of b1. Remove from B (as root).
    r = w["as_"](w["root"]).delete(f"/api/admin/workspaces/{w['B'].id}/members/{w['mixed'].id}")
    assert r.status_code == 204
    assert AdminBotMemberships.get(w["mixed"].id, w["b1"].id) is None
    assert Workspaces.get_membership(w["mixed"].id, w["A"].id).role == "admin"
    assert w["as_"](w["mixed"]).get(f"/api/admin/bots/{w['b1'].slug}").status_code == 403


def test_workspace_admin_cannot_remove_another_workspace_admin(world):
    w = world
    r = w["as_"](w["wa"]).delete(f"/api/admin/workspaces/{w['A'].id}/members/{w['mixed'].id}")
    assert r.status_code == 403
    r = w["as_"](w["wa"]).delete(f"/api/admin/workspaces/{w['A'].id}/members/{w['ba'].id}")
    assert r.status_code == 204


def test_bot_grant_requires_workspace_membership(world):
    """A Workspace Admin can't pull an outsider into a bot without an invite."""
    w = world
    r = w["as_"](w["wa"]).post(f"/api/admin/bots/{w['a1'].slug}/admins",
                               json={"admin_id": w["stranger"].id, "role": "admin"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_workspace_member"


# ------------------------------------------------------------------ workspace CRUD


def test_only_superadmin_creates_and_deletes_workspaces(world):
    w = world
    slug = _u("new")
    assert w["as_"](w["wa"]).post("/api/admin/workspaces", json={"name": "N", "slug": slug}).status_code == 403
    r = w["as_"](w["root"]).post("/api/admin/workspaces", json={"name": "N", "slug": slug})
    assert r.status_code == 201
    assert w["as_"](w["root"]).post("/api/admin/workspaces", json={"name": "N", "slug": slug}).status_code == 409
    assert w["as_"](w["root"]).delete(f"/api/admin/workspaces/{slug}").status_code == 204
    # A workspace with live bots can't be deleted.
    r = w["as_"](w["root"]).delete(f"/api/admin/workspaces/{w['A'].id}")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "workspace_has_bots"


def test_workspace_admin_can_rename_own_workspace(world):
    w = world
    assert w["as_"](w["wa"]).patch(f"/api/admin/workspaces/{w['A'].id}", json={"name": "Renamed"}).status_code == 200
    assert w["as_"](w["wa"]).patch(f"/api/admin/workspaces/{w['B'].id}", json={"name": "X"}).status_code == 403


# ------------------------------------------------------------------ single superadmin


def test_enforce_single_superadmin(isolated_db, monkeypatch):
    from models.admin_users import AdminUsers
    from models.workspaces import DEFAULT_WORKSPACE_ID, Workspaces
    from services.auth.bootstrap import enforce_single_superadmin

    boot = AdminUsers.insert(id=_u("adm"), email="boot@x.example", is_active=True, is_superadmin=True)
    extra = AdminUsers.insert(id=_u("adm"), email="extra@x.example", is_active=True, is_superadmin=True)
    monkeypatch.setenv("AUTH_BOOTSTRAP_SUPERADMIN_EMAIL", "boot@x.example")
    enforce_single_superadmin()
    assert AdminUsers.get_by_id(boot.id).is_superadmin is True
    assert AdminUsers.get_by_id(extra.id).is_superadmin is False
    # The demoted one keeps reaching the pre-workspace bots.
    assert Workspaces.get_membership(extra.id, DEFAULT_WORKSPACE_ID).role == "admin"


def test_enforce_single_superadmin_leaves_things_alone_without_account(isolated_db, monkeypatch):
    from models.admin_users import AdminUsers
    from services.auth.bootstrap import enforce_single_superadmin

    a = AdminUsers.insert(id=_u("adm"), email="a@x.example", is_active=True, is_superadmin=True)
    monkeypatch.setenv("AUTH_BOOTSTRAP_SUPERADMIN_EMAIL", "nobody-yet@x.example")
    enforce_single_superadmin()
    assert AdminUsers.get_by_id(a.id).is_superadmin is True


def test_only_bootstrap_pending_row_makes_a_superadmin(isolated_db, monkeypatch):
    from models.pending_admins import PendingAdmins
    from services.auth.base import Principal
    from services.auth.user_resolver import resolve_or_create_admin

    monkeypatch.setenv("AUTH_BOOTSTRAP_SUPERADMIN_EMAIL", "boot@x.example")
    PendingAdmins.create(email="boot@x.example", invited_by=None, is_superadmin=True, bot_assignments=[])
    first = resolve_or_create_admin(Principal(issuer="https://idp", subject="s1", email="boot@x.example",
                                              email_verified=True, name=None, raw_claims={}))
    assert first.is_superadmin is True
    # A second "bootstrap-looking" row for another address does nothing.
    PendingAdmins.create(email="other@x.example", invited_by=None, is_superadmin=True, bot_assignments=[])
    second = resolve_or_create_admin(Principal(issuer="https://idp", subject="s2", email="other@x.example",
                                               email_verified=True, name=None, raw_claims={}))
    assert second.is_superadmin is False
