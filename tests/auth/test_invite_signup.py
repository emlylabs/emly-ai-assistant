"""Invite → login → (built-in issuer) sign-up.

The invitation email links to ``/accept-invite?token=…``; signed out, that
goes to the login page with ``login_hint`` (and, for the built-in issuer
only, the invite token). With the built-in issuer an invited address with
no account can create one there, and an invitee can reset a password,
both only with a 6-digit code emailed to the invited address: the link
alone is not enough. There is no open sign-up. External IdPs handle their
own sign-up; the app never sends them the token.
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


@pytest.fixture
def mail(monkeypatch):
    """Email on; capture the codes the sign-in page would email."""
    from services import email_service
    from services.scheduler import scheduler

    sent: list[dict] = []
    monkeypatch.setattr(email_service, "email_enabled", lambda: True)

    def fake_add_job(fn, args=None, **kwargs):
        if getattr(fn, "__name__", "") == "send_code_email":
            sent.append({"purpose": args[0], "email": args[1], "code": args[2]})

    monkeypatch.setattr(scheduler, "add_job", fake_add_job)
    return sent


def _start(client, token):
    return client.post("/api/auth/local/email-code", data=_oauth(invite=token))


def _finish(client, token, code, *, purpose="signup", password=PASSWORD, confirm=None, name="New Person"):
    data = _oauth(invite=token, purpose=purpose, code=code, name=name,
                  new_password=password, new_password_confirm=confirm or password)
    return client.post("/api/auth/local/email-code/verify", data=data)


def _signup(client, invite, mail):
    _start(client, invite.token)
    return _finish(client, invite.token, mail[-1]["code"])


def test_invite_link_offers_an_emailed_code(issuer, invite):
    r = _get_form(issuer, invite=invite.token, login_hint=invite.email)
    assert r.status_code == 200
    assert "Create your account" in r.text and 'action="/api/auth/local/email-code"' in r.text
    assert invite.email in r.text
    assert 'name="new_password"' not in r.text  # no password before the code


def test_signup_needs_the_emailed_code(issuer, invite, mail):
    from models.local_credentials import LocalCredentials

    r = _start(issuer, invite.token)
    assert r.status_code == 200 and 'action="/api/auth/local/email-code/verify"' in r.text
    assert len(mail) == 1 and mail[0]["email"] == invite.email and mail[0]["purpose"] == "signup"
    code = mail[0]["code"]
    assert code not in r.text  # only the inbox gets it
    r = _finish(issuer, invite.token, code)
    assert r.status_code == 302, r.text
    assert "code" in parse_qs(urlparse(r.headers["location"]).query)
    assert LocalCredentials.get(f"bootstrap:{invite.email}") is not None
    # The same password then works on the normal sign-in form.
    r = issuer.post("/api/auth/local/authorize", data=_oauth(email=invite.email, password=PASSWORD))
    assert r.status_code == 302
    # Single use.
    assert _finish(issuer, invite.token, code).status_code == 200


def test_invite_link_alone_cannot_set_the_password(issuer, invite, mail):
    """Review finding: someone who saw the link (another admin, a viewer,
    a forwarded email) must not be able to create the invitee's account."""
    from models.local_credentials import LocalCredentials

    _start(issuer, invite.token)
    for guess in ("000000", "123456", "999999"):
        r = _finish(issuer, invite.token, guess)
        assert r.status_code == 200 and "wrong or has expired" in r.text
    assert LocalCredentials.get(f"bootstrap:{invite.email}") is None


def test_code_is_dead_after_five_wrong_tries(issuer, invite, mail):
    from models.local_credentials import LocalCredentials

    _start(issuer, invite.token)
    code = mail[-1]["code"]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        _finish(issuer, invite.token, wrong)
    assert _finish(issuer, invite.token, code).status_code == 200
    assert LocalCredentials.get(f"bootstrap:{invite.email}") is None


def test_code_is_bound_to_its_invitation(issuer, invite, mail):
    """A code issued for one invitation doesn't work with another invite
    to the same address (e.g. after a re-invite replaced the link)."""
    from models.local_credentials import LocalCredentials
    from models.pending_admins import PendingAdmins

    _start(issuer, invite.token)
    code = mail[-1]["code"]
    other = PendingAdmins.create_workspace_invite(
        email=invite.email, invited_by=invite.invited_by, workspace_id=invite.target_workspace_id,
        workspace_role="member", bot_assignments=invite.bot_assignments)
    assert _finish(issuer, other.token, code).status_code == 200
    assert LocalCredentials.get(f"bootstrap:{invite.email}") is None


def test_signup_then_first_login_creates_admin_and_moves_credential(issuer, invite, mail):
    from models.local_credentials import LocalCredentials
    from services.auth.base import Principal
    from services.auth.user_resolver import resolve_or_create_admin

    _signup(issuer, invite, mail)
    set_at = LocalCredentials.get(f"bootstrap:{invite.email}").password_set_at
    admin = resolve_or_create_admin(Principal(issuer="http://testserver", subject=invite.email,
                                              email=invite.email, email_verified=True))
    moved = LocalCredentials.get(admin.id)
    assert moved is not None and LocalCredentials.get(f"bootstrap:{invite.email}") is None
    # A move, not a new password: sessions started at sign-up survive it.
    assert moved.password_set_at == set_at


@pytest.mark.parametrize("case", ["bad_token", "revoked", "expired"])
def test_no_code_without_an_open_invite(issuer, invite, mail, case):
    from datetime import datetime, timedelta

    from models.pending_admins import PendingAdmin, PendingAdmins

    token = invite.token
    if case == "bad_token":
        token = "not-a-real-token"
    elif case == "revoked":
        PendingAdmins.mark_revoked(invite.id, None)
    elif case == "expired":
        PendingAdmin.update(expires_at=datetime.utcnow() - timedelta(days=1)).where(
            PendingAdmin.id == invite.id).execute()
    r = _start(issuer, token)
    assert r.status_code == 200 and "no longer valid" in r.text
    assert mail == []


def test_revoked_after_the_code_was_sent(issuer, invite, mail):
    from models.local_credentials import LocalCredentials
    from models.pending_admins import PendingAdmins

    _start(issuer, invite.token)
    PendingAdmins.mark_revoked(invite.id, None)
    r = _finish(issuer, invite.token, mail[-1]["code"])
    assert "no longer valid" in r.text
    assert LocalCredentials.get(f"bootstrap:{invite.email}") is None


def test_no_token_no_signup(issuer, invite):
    r = _get_form(issuer, login_hint=invite.email)
    assert "Create your account" not in r.text and "Forgot your password" not in r.text
    assert 'action="/api/auth/local/authorize"' in r.text


def test_email_off_explains_instead_of_sending(issuer, invite, monkeypatch):
    from models.admin_email_codes import AdminEmailCodes
    from services import email_service

    monkeypatch.setattr(email_service, "email_enabled", lambda: False)
    r = _start(issuer, invite.token)
    assert "can&#x27;t send email" in r.text
    assert AdminEmailCodes.get("signup", invite.email) is None


def test_codes_are_not_mailed_more_than_once_a_minute(issuer, invite, mail):
    _start(issuer, invite.token)
    r = _start(issuer, invite.token)
    assert len(mail) == 1 and "less than a minute ago" in r.text


def test_weak_password_keeps_the_code(issuer, invite, mail):
    from models.local_credentials import LocalCredentials

    _start(issuer, invite.token)
    code = mail[-1]["code"]
    r = _finish(issuer, invite.token, code, password="short")
    assert r.status_code == 200 and 'action="/api/auth/local/email-code/verify"' in r.text
    assert LocalCredentials.get(f"bootstrap:{invite.email}") is None
    assert _finish(issuer, invite.token, code).status_code == 302  # code still good


# --------------------------------------------------------------- password reset


def test_existing_account_gets_sign_in_with_reset(issuer, invite):
    from models.admin_users import AdminUsers

    AdminUsers.insert(id=f"adm-{uuid.uuid4().hex[:6]}", email=invite.email, is_active=True)
    r = _get_form(issuer, invite=invite.token)
    assert "Create your account" not in r.text
    assert f'value="{invite.email}"' in r.text  # prefilled
    assert "Forgot your password?" in r.text


def test_invitee_can_reset_a_password_someone_else_set(issuer, invite, mail, monkeypatch):
    """Review finding 2: a password set for the invitee's address by
    someone else (before codes existed) must not lock the real person
    out. With the invitation and the emailed code they replace it, and
    sessions opened with the old password end."""
    from datetime import datetime, timedelta, timezone

    from models.local_credentials import LocalCredentials
    from routes import auth_issuer
    from services.auth import email_codes
    from services.auth.issuer.passwords import hash_password

    LocalCredentials.upsert(f"bootstrap:{invite.email}", hash_password("set-by-someone-else-1"))
    old_session_started = datetime.now(timezone.utc) - timedelta(minutes=5)
    LocalCredential = __import__("models.local_credentials", fromlist=["LocalCredential"]).LocalCredential
    LocalCredential.update(password_set_at=(old_session_started - timedelta(minutes=5)).replace(tzinfo=None)).where(
        LocalCredential.admin_id == f"bootstrap:{invite.email}").execute()
    assert not auth_issuer._password_changed_since(invite.email, old_session_started)

    r = _start(issuer, invite.token)
    assert "Choose a new password" in r.text and mail[-1]["purpose"] == "reset"
    r = _finish(issuer, invite.token, mail[-1]["code"], purpose="reset", password="the-real-persons-pw")
    assert r.status_code == 302, r.text
    assert issuer.post("/api/auth/local/authorize", data=_oauth(
        email=invite.email, password="set-by-someone-else-1")).status_code == 200  # old one refused
    assert issuer.post("/api/auth/local/authorize", data=_oauth(
        email=invite.email, password="the-real-persons-pw")).status_code == 302
    # The other person's open session can't be refreshed any more.
    assert auth_issuer._password_changed_since(invite.email, old_session_started)
    assert email_codes.AdminEmailCodes.get("reset", invite.email) is None  # used up


def test_reset_needs_the_code(issuer, invite, mail):
    from models.admin_users import AdminUsers
    from models.local_credentials import LocalCredentials
    from services.auth.issuer.passwords import hash_password, verify_password

    admin = AdminUsers.insert(id=f"adm-{uuid.uuid4().hex[:6]}", email=invite.email, is_active=True)
    LocalCredentials.upsert(admin.id, hash_password("original-password-1"))
    _start(issuer, invite.token)
    r = _finish(issuer, invite.token, "000000" if mail[-1]["code"] != "000000" else "111111",
                purpose="reset", password="attacker-password-1")
    assert r.status_code == 200
    assert verify_password("original-password-1", LocalCredentials.get_password_hash(admin.id))


# ------------------------------------------------- passwords left by ended invites


def test_revoking_the_last_invite_removes_an_unused_signup_password(issuer, invite, mail):
    from models.local_credentials import LocalCredentials
    from models.pending_admins import PendingAdmins
    from services.auth.email_codes import remove_orphan_signup_credential

    _signup(issuer, invite, mail)
    second = PendingAdmins.create_workspace_invite(
        email=invite.email, invited_by=invite.invited_by, workspace_id=invite.target_workspace_id,
        workspace_role="member", bot_assignments=invite.bot_assignments)
    PendingAdmins.mark_revoked(invite.id, None)
    assert not remove_orphan_signup_credential(invite.email, reason="test")  # another invite is open
    assert LocalCredentials.get(f"bootstrap:{invite.email}") is not None
    PendingAdmins.mark_revoked(second.id, None)
    assert remove_orphan_signup_credential(invite.email, reason="test")
    assert LocalCredentials.get(f"bootstrap:{invite.email}") is None


def test_expiry_sweep_removes_unused_signup_passwords(issuer, invite, mail):
    from datetime import datetime, timedelta

    from models.local_credentials import LocalCredentials
    from models.pending_admins import PendingAdmin
    from services.invite_email import sweep_expired_invites

    _signup(issuer, invite, mail)
    PendingAdmin.update(expires_at=datetime.utcnow() - timedelta(minutes=1)).where(
        PendingAdmin.id == invite.id).execute()
    sweep_expired_invites()
    assert LocalCredentials.get(f"bootstrap:{invite.email}") is None


def test_cleanup_never_touches_the_configured_superadmin(isolated_db, monkeypatch):
    from models.local_credentials import LocalCredentials
    from services.auth.email_codes import remove_orphan_signup_credential
    from services.auth.issuer.passwords import hash_password

    monkeypatch.setenv("AUTH_BOOTSTRAP_SUPERADMIN_EMAIL", "boss@x.example")
    LocalCredentials.upsert("bootstrap:boss@x.example", hash_password("first-boot-password"))
    assert not remove_orphan_signup_credential("boss@x.example", reason="test")
    assert LocalCredentials.get("bootstrap:boss@x.example") is not None
    LocalCredentials.delete("bootstrap:boss@x.example")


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


# -------- browser sign-out (end_session_endpoint) --------
# The admin UI navigates to the discovery doc's end_session_endpoint after
# sign-out. It used to answer only POST, so the browser got "Not found".


def test_end_session_redirects_back_to_the_app(issuer):
    r = issuer.get(
        "/api/auth/local/logout",
        params={"post_logout_redirect_uri": "http://testserver", "client_id": "emly-admin-console"},
    )
    assert r.status_code == 302
    assert r.headers["location"] == "http://testserver"


@pytest.mark.parametrize("target", ["https://evil.example/", "javascript:alert(1)", "//evil.example/"])
def test_end_session_refuses_other_origins(issuer, target):
    r = issuer.get("/api/auth/local/logout", params={"post_logout_redirect_uri": target})
    assert r.status_code == 302
    assert r.headers["location"] == "http://testserver/login"


def test_end_session_without_a_target_goes_to_sign_in(issuer):
    r = issuer.get("/api/auth/local/logout")
    assert r.status_code == 302
    assert r.headers["location"] == "http://testserver/login"
