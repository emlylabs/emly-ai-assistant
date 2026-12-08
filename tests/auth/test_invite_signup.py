"""Invite → login → (built-in issuer) sign-up.

The invitation email links to ``/accept-invite?token=…``; signed out, that
goes to the login page with ``login_hint`` (and, for the built-in issuer
only, the invite token). With the built-in issuer an invited address with
no account can create one there. The token is required: it proves the
person can read the inbox. There is no open sign-up. External IdPs handle
their own sign-up; the app never sends them the token.
"""
from __future__ import annotations

import tempfile
import uuid
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PASSWORD = "a-good-long-passphrase"
REDIRECT = "http://testserver/api/admin/auth/callback"


@pytest.fixture
def issuer(isolated_db, monkeypatch):
    from services.auth import ratelimit

    monkeypatch.setitem(ratelimit._LIMITS, "local_authorize", "1000/minute")
    monkeypatch.setitem(ratelimit._LIMITS, "local_signup", "1000/minute")
    monkeypatch.setenv("APP_BASE_URL", "http://testserver")
    monkeypatch.setenv("AUTH_OIDC_ISSUER", "http://testserver")
    monkeypatch.setenv("AUTH_OIDC_AUDIENCE", "emly-admin-api")
    monkeypatch.setenv("AUTH_OIDC_CLIENT_ID", "emly-admin-console")
    monkeypatch.setenv("AUTH_OIDC_ALLOWED_REDIRECT_URIS", REDIRECT)
    monkeypatch.setenv("AUTH_LOCAL_ISSUER_ENABLED", "true")
    monkeypatch.setenv("AUTH_LOCAL_KEYS_DIR", tempfile.mkdtemp(prefix="signup-keys-"))
    monkeypatch.setenv("AUTH_LOCAL_KEY_BITS", "2048")
    from services.auth.factory import reset_for_tests as reset_provider
    from services.auth.issuer.factory import reset_for_tests as reset_issuer

    reset_provider()
    reset_issuer()
    from routes import auth_issuer

    app = FastAPI()
    app.include_router(auth_issuer.router)
    yield TestClient(app, base_url="http://testserver", follow_redirects=False)
    reset_provider()
    reset_issuer()


@pytest.fixture
def invite(isolated_db):
    """An open Bot Admin invite from a Workspace Admin."""
    from models.admin_users import AdminUsers
    from models.bots import Bots
    from models.pending_admins import PendingAdmins
    from models.workspaces import WS_ROLE_ADMIN, Workspaces

    ws = Workspaces.create(slug=f"s-{uuid.uuid4().hex[:6]}", name="S")
    bot = Bots.insert(id=f"bot-{uuid.uuid4().hex[:8]}", slug=f"s-{uuid.uuid4().hex[:6]}", name="S", workspace_id=ws.id)
    inviter = AdminUsers.insert(id=f"adm-{uuid.uuid4().hex[:6]}", email="lead@x.example", is_active=True)
    Workspaces.add_member(inviter.id, ws.id, WS_ROLE_ADMIN)
    email = f"new-{uuid.uuid4().hex[:6]}@x.example"
    return PendingAdmins.create_workspace_invite(
        email=email, invited_by=inviter.id, workspace_id=ws.id, workspace_role="member",
        bot_assignments=[{"bot_id": bot.id, "role": "admin"}],
    )


def _oauth(**extra):
    return {
        "client_id": "emly-admin-console",
        "redirect_uri": REDIRECT,
        "state": "abc-state-1234567890",
        "nonce": "nonce-abcdef1234",
        "code_challenge": "abcdef-12345_67890-abcdef-1234567890ab",
        "code_challenge_method": "S256",
        "scope": "openid email profile",
        **extra,
    }


def _get_form(client, **extra):
    return client.get("/api/auth/local/authorize", params={"response_type": "code", **_oauth(**extra)})


def _signup(client, **extra):
    data = _oauth(new_password=PASSWORD, new_password_confirm=PASSWORD, name="New Person", **extra)
    return client.post("/api/auth/local/signup", data=data)


def test_invite_link_shows_create_account(issuer, invite):
    r = _get_form(issuer, invite=invite.token, login_hint=invite.email)
    assert r.status_code == 200
    assert "Create your account" in r.text and 'action="/api/auth/local/signup"' in r.text
    assert invite.email in r.text


def test_signup_creates_password_and_signs_in(issuer, invite):
    from models.local_credentials import LocalCredentials

    r = _signup(issuer, email=invite.email, invite=invite.token)
    assert r.status_code == 302, r.text
    assert "code" in parse_qs(urlparse(r.headers["location"]).query)
    assert LocalCredentials.get(f"bootstrap:{invite.email}") is not None
    # The same password then works on the normal sign-in form.
    r = issuer.post("/api/auth/local/authorize",
                    data=_oauth(email=invite.email, password=PASSWORD))
    assert r.status_code == 302


def test_signup_then_first_login_creates_admin_and_moves_credential(issuer, invite):
    from models.local_credentials import LocalCredentials
    from services.auth.base import Principal
    from services.auth.user_resolver import resolve_or_create_admin

    _signup(issuer, email=invite.email, invite=invite.token)
    admin = resolve_or_create_admin(Principal(issuer="http://testserver", subject=invite.email,
                                              email=invite.email, email_verified=True))
    assert LocalCredentials.get(admin.id) is not None
    assert LocalCredentials.get(f"bootstrap:{invite.email}") is None


@pytest.mark.parametrize("case", ["wrong_email", "bad_token", "revoked", "existing_account"])
def test_signup_refused_without_a_matching_open_invite(issuer, invite, case):
    from models.admin_users import AdminUsers
    from models.local_credentials import LocalCredentials
    from models.pending_admins import PendingAdmins

    email, token = invite.email, invite.token
    if case == "wrong_email":
        email = "someone-else@x.example"
    elif case == "bad_token":
        token = "not-a-real-token"
    elif case == "revoked":
        PendingAdmins.mark_revoked(invite.id, None)
    elif case == "existing_account":
        AdminUsers.insert(id=f"adm-{uuid.uuid4().hex[:6]}", email=invite.email, is_active=True)
    r = _signup(issuer, email=email, invite=token)
    assert r.status_code == 200
    assert "no longer valid" in r.text
    assert LocalCredentials.get(f"bootstrap:{email}") is None


def test_no_token_no_signup_form(issuer, invite):
    r = _get_form(issuer, login_hint=invite.email)
    assert "Create your account" not in r.text
    assert 'action="/api/auth/local/authorize"' in r.text


def test_existing_account_gets_sign_in_form(issuer, invite):
    from models.admin_users import AdminUsers

    AdminUsers.insert(id=f"adm-{uuid.uuid4().hex[:6]}", email=invite.email, is_active=True)
    r = _get_form(issuer, invite=invite.token)
    assert "Create your account" not in r.text
    assert f'value="{invite.email}"' in r.text  # prefilled


def test_weak_password_keeps_the_signup_form(issuer, invite):
    from models.local_credentials import LocalCredentials

    data = _oauth(email=invite.email, invite=invite.token, new_password="short", new_password_confirm="short")
    r = issuer.post("/api/auth/local/signup", data=data)
    assert r.status_code == 200 and "Create your account" in r.text
    assert LocalCredentials.get(f"bootstrap:{invite.email}") is None


# ----------------------------------------------------------------- /auth/login


@pytest.mark.parametrize("embedded", [True, False])
def test_login_redirect_carries_invite_hints(invite, monkeypatch, embedded):
    from routes import auth as auth_routes

    if embedded:
        monkeypatch.delenv("AUTH_OIDC_ISSUER", raising=False)
    else:
        monkeypatch.setenv("AUTH_OIDC_ISSUER", "https://idp.example.com")
        monkeypatch.setenv("APP_BASE_URL", "https://app.example.com")
    params = auth_routes._invite_login_params(f"/accept-invite?token={invite.token}")
    assert params["login_hint"] == invite.email
    # The token only ever goes to the built-in issuer.
    assert ("invite" in params) is embedded
    assert auth_routes._invite_login_params("/bots") == {}
    assert auth_routes._invite_login_params("/accept-invite?token=nope") == {}


@pytest.mark.parametrize("query", [
    "token=abc_DEF-123",
    "token=abc&ws=default",
])
def test_signed_out_invite_link_keeps_token_through_login_redirect(query, monkeypatch):
    """The email link hits the UI catch-all signed out; the redirect to
    login must keep ``?token=`` or the sign-in page can't offer
    "Create your account" (regression: only the path was kept)."""
    from starlette.requests import Request

    import main
    from routes.auth import _is_safe_return_to

    monkeypatch.setenv("APP_BASE_URL", "https://app.example")
    request = Request({
        "type": "http", "method": "GET", "scheme": "https", "server": ("app.example", 443),
        "path": "/accept-invite", "query_string": query.encode(), "headers": [],
    })
    url = urlparse(main._login_redirect_target(request))
    assert (url.scheme, url.netloc, url.path) == ("https", "app.example", "/api/admin/auth/login")
    params = parse_qs(url.query)
    assert list(params) == ["return_to"]  # nothing leaked out of return_to
    assert params["return_to"] == [f"/accept-invite?{query}"]
    assert _is_safe_return_to(params["return_to"][0])


def test_login_redirect_without_query_is_unchanged(monkeypatch):
    from starlette.requests import Request

    import main

    monkeypatch.setenv("APP_BASE_URL", "https://app.example")
    request = Request({
        "type": "http", "method": "GET", "scheme": "https", "server": ("app.example", 443),
        "path": "/bots/abc/config", "query_string": b"", "headers": [],
    })
    assert main._login_redirect_target(request) == (
        "https://app.example/api/admin/auth/login?return_to=/bots/abc/config"
    )
