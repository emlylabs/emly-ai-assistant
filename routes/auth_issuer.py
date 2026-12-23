"""Embedded OIDC issuer — FastAPI routes.

Mounted only when ``AUTH_LOCAL_ISSUER_ENABLED=true`` (the default). The shape
matches a standard OIDC IdP so ``services/auth/oidc.py`` can verify tokens
through the same code path it uses for any external IdP.

Endpoints:

- ``GET /.well-known/openid-configuration`` — discovery doc.
- ``GET /.well-known/jwks.json`` — public JWKS from the keystore.
- ``GET  /api/auth/local/authorize`` — minimal HTML login form.
- ``POST /api/auth/local/authorize`` — verify creds, mint code, redirect.
- ``POST /api/auth/local/email-code`` and ``…/email-code/verify`` —
  invitations only: email a 6-digit code to the invited address, then
  check it and set the password (new account, or a reset) and sign in.
  The invitation token alone can't set a password; there is no open
  sign-up (``services.auth.email_codes``).
- ``POST /api/auth/local/token`` — exchange code for access + id tokens;
  also accepts ``grant_type=refresh_token`` for BFF silent renewal.
- ``POST /api/auth/local/logout`` — issuer-side logout. Accepts an
  optional ``refresh_token`` form field to revoke the BFF token.
- ``GET /api/auth/local/logout`` — the discovery doc's
  ``end_session_endpoint``, where the admin UI sends the browser after
  sign-out. Redirects to ``post_logout_redirect_uri`` when it is on an
  allowed origin, else to the sign-in page.

Password reset outside an open invitation is not offered.
"""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone
from html import escape as html_escape
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from models.admin_users import AdminUsers
from models.local_credentials import LocalCredentials
from services.auth.issuer.factory import (
    access_token_ttl_seconds,
    allowed_redirect_uris,
    configured_audience,
    configured_client_id,
    get_code_store,
    get_keystore,
    get_refresh_store,
    issuer_url,
    lockout_duration_seconds,
    lockout_threshold,
    refresh_token_ttl_seconds,
)
from services.auth.issuer.flows import (
    CodeExchangeError,
    FlowError,
    InvalidAuthorizeRequest,
    InvalidRedirectUriError,
    UnknownClientError,
    check_client,
    consume_code,
    consume_refresh_token,
    issue_code,
    issue_refresh_token,
    parse_authorize_request,
)
from services.audit import audit
from services.auth.issuer.passwords import (
    hash_password,
    min_password_length,
    needs_rehash,
    new_password_problem,
    verify_password,
)
from services.auth.ratelimit import rate_limit
from services.auth.issuer.tokens import mint_access_token, mint_id_token

log = logging.getLogger(__name__)

router = APIRouter()


# -------- discovery --------


@router.get("/.well-known/openid-configuration", include_in_schema=False)
async def openid_configuration(request: Request) -> JSONResponse:
    base = issuer_url(request)
    doc = {
        "issuer": base,
        "authorization_endpoint": f"{base}/api/auth/local/authorize",
        "token_endpoint": f"{base}/api/auth/local/token",
        "jwks_uri": f"{base}/.well-known/jwks.json",
        "end_session_endpoint": f"{base}/api/auth/local/logout",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": ["RS256"],
        "scopes_supported": ["openid", "email", "profile", "offline_access"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
        "code_challenge_methods_supported": ["S256"],
    }
    return JSONResponse(doc)


@router.get("/.well-known/jwks.json", include_in_schema=False)
async def jwks() -> JSONResponse:
    return JSONResponse(get_keystore().jwks_dict())


# -------- authorize --------


# BotForge token sheet — see ui/app/globals.css for the canonical version.
# Inlined here because this page is served outside the React app shell.
# The doubled curly braces are escaped for the str.format(...) call below.
_AUTHORIZE_FORM_HTML = """<!doctype html>
<html lang="en" data-theme="ink" data-density="comfortable">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Sign in &middot; Emly</title>
  <style>
    :root {{
      --bg:      oklch(97% 0.012 80);
      --surface: oklch(99% 0.005 80);
      --fg:      oklch(20% 0.02 60);
      --muted:   oklch(48% 0.015 60);
      --border:  oklch(89% 0.012 80);
      --accent:  oklch(58% 0.16 35);

      --font-display: "Iowan Old Style", Charter, Georgia, serif;
      --font-body:    -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
      --font-mono:    ui-monospace, "JetBrains Mono", "SF Mono", Menlo, monospace;

      --accent-soft: color-mix(in oklch, var(--accent) 13%, transparent);
      --fg-soft:     color-mix(in oklch, var(--fg) 5%, transparent);
      --paper:       color-mix(in oklch, var(--surface) 84%, var(--bg));

      --error:      oklch(58% 0.18 28);
      --error-soft: color-mix(in oklch, var(--error) 14%, transparent);

      --radius: 8px;
    }}
    [data-theme="ink"] {{
      --bg:      oklch(18% 0.02 60);
      --surface: oklch(23% 0.018 60);
      --fg:      oklch(96% 0.008 80);
      --muted:   oklch(73% 0.015 70);
      --border:  oklch(34% 0.018 60);
      --paper:   oklch(15% 0.018 60);
    }}

    *, *::before, *::after {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: var(--bg);
      color: var(--fg);
      font-family: var(--font-body);
      font-size: 14px;
      line-height: 1.55;
      -webkit-font-smoothing: antialiased;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px;
    }}

    h1 {{
      margin: 0;
      font-family: var(--font-display);
      font-size: 28px;
      font-weight: 600;
      letter-spacing: -0.018em;
      line-height: 1.15;
    }}

    .eyebrow {{
      font-family: var(--font-mono);
      font-size: 11px;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: var(--muted);
    }}
    .eyebrow::before {{
      content: "";
      display: inline-block;
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: var(--accent);
      margin-right: 8px;
      vertical-align: 1px;
    }}

    .card {{
      width: 100%;
      max-width: 380px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 28px;
    }}

    label {{
      display: block;
      margin-top: 16px;
      color: var(--muted);
      font-size: 12px;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      margin-bottom: 6px;
    }}

    input[type="email"], input[type="password"], input[type="text"] {{
      width: 100%;
      min-height: 38px;
      padding: 8px 12px;
      background: color-mix(in oklch, var(--surface) 72%, var(--bg));
      border: 1px solid var(--border);
      border-radius: 6px;
      color: var(--fg);
      font: inherit;
      transition: border-color .15s, box-shadow .15s;
    }}
    input:focus {{
      outline: none;
      border-color: var(--fg);
      box-shadow: 0 0 0 3px var(--fg-soft);
    }}

    button {{
      display: block;
      width: 100%;
      margin-top: 24px;
      min-height: 40px;
      padding: 10px 16px;
      background: var(--fg);
      color: var(--surface);
      border: 1px solid var(--fg);
      border-radius: var(--radius);
      font-family: inherit;
      font-size: 14px;
      font-weight: 600;
      letter-spacing: -0.005em;
      cursor: pointer;
      transition: background .16s, transform .08s;
    }}
    button:hover {{ background: color-mix(in oklch, var(--fg) 88%, var(--surface)); }}
    button:active {{ transform: translateY(1px); }}
    button.secondary {{
      margin-top: 10px;
      background: transparent;
      color: var(--muted);
      border-color: var(--border);
      font-weight: 500;
    }}
    button.secondary:hover {{ background: var(--fg-soft); color: var(--fg); }}

    p.muted {{
      margin: 12px 0 0;
      color: var(--muted);
      font-size: 13px;
    }}
    input[readonly] {{ opacity: .75; }}

    .err {{
      margin-top: 16px;
      padding: 10px 12px;
      background: var(--error-soft);
      border: 1px solid color-mix(in oklch, var(--error) 40%, transparent);
      border-radius: 6px;
      color: var(--fg);
      font-size: 13px;
    }}
  </style>
</head>
<body>
  <main class="card">
    <p class="eyebrow">Emly admin</p>
    <h1 style="margin-top: 8px;">{title}</h1>
    <form method="post" action="{form_action}">
      <input type="hidden" name="client_id" value="{client_id}">
      <input type="hidden" name="redirect_uri" value="{redirect_uri}">
      <input type="hidden" name="state" value="{state}">
      <input type="hidden" name="nonce" value="{nonce}">
      <input type="hidden" name="code_challenge" value="{code_challenge}">
      <input type="hidden" name="code_challenge_method" value="{code_challenge_method}">
      <input type="hidden" name="scope" value="{scope}">
      {extra_hidden}
      {fields_html}
      <button type="submit">{button_label}</button>
      {secondary_html}
      {error_html}
    </form>
  </main>
</body>
</html>
"""


_SIGN_IN_FIELDS = """<label for="email">Email</label>
      <input id="email" name="email" type="email" required autofocus autocomplete="username" value="{email}">
      <label for="password">Password</label>
      <input id="password" name="password" type="password" required autocomplete="current-password">"""

# Second step when the credential is flagged ``must_change``. The current
# password is asked for again rather than carried in a hidden field, so the
# plaintext never appears in the page.
_CHANGE_PASSWORD_FIELDS = """<p class="muted">You need to choose a new password before signing in.</p>
      <label for="email">Email</label>
      <input id="email" name="email" type="email" required readonly value="{email}" autocomplete="username">
      <label for="password">Current password</label>
      <input id="password" name="password" type="password" required autofocus autocomplete="current-password">
      <label for="new_password">New password (at least {min_len} characters)</label>
      <input id="new_password" name="new_password" type="password" required minlength="{min_len}" autocomplete="new-password">
      <label for="new_password_confirm">Repeat new password</label>
      <input id="new_password_confirm" name="new_password_confirm" type="password" required minlength="{min_len}" autocomplete="new-password">"""


# Invitations, built-in sign-in only. Creating the account (or choosing a
# new password) takes a code emailed to the invited address, so holding
# the invitation link is not enough: ``services.auth.email_codes``.
_EMAIL_CODE_START_FIELDS = {
    "signup": """<p class="muted">You've been invited. To create your account, we'll email a 6-digit code to this address to confirm it's yours.</p>
      <label for="email">Email</label>
      <input id="email" type="email" readonly value="{email}" autocomplete="username">""",
    "reset": """<p class="muted">We'll email a 6-digit code to this address. Enter it on the next page to choose a new password.</p>
      <label for="email">Email</label>
      <input id="email" type="email" readonly value="{email}" autocomplete="username">""",
}

_EMAIL_CODE_FINISH_FIELDS = """<p class="muted">{notice}</p>
      <label for="email">Email</label>
      <input id="email" type="email" readonly value="{email}" autocomplete="username">
      <label for="code">6-digit code from the email</label>
      <input id="code" name="code" type="text" required autofocus inputmode="numeric" autocomplete="one-time-code" pattern="[0-9 ]{{6,7}}" maxlength="7">
      {name_field}
      <label for="new_password">{password_label} (at least {min_len} characters)</label>
      <input id="new_password" name="new_password" type="password" required minlength="{min_len}" autocomplete="new-password">
      <label for="new_password_confirm">Repeat password</label>
      <input id="new_password_confirm" name="new_password_confirm" type="password" required minlength="{min_len}" autocomplete="new-password">"""

_NAME_FIELD = """<label for="name">Your name</label>
      <input id="name" name="name" type="text" maxlength="255" autocomplete="name">"""

_EMAIL_CODE_START = "/api/auth/local/email-code"
_EMAIL_CODE_FINISH = "/api/auth/local/email-code/verify"

_INVALID_INVITE = "This invitation link is no longer valid. Ask for a new invitation."
_EMAIL_OFF = ("This server can't send email, so the code can't be delivered. "
              "Ask your administrator to set up email.")
_BAD_CODE = "That code is wrong or has expired. Use the latest email, or send a new code."


def _open_invite(token: str | None, email: str | None = None):
    """The pending invite behind ``token`` if it is still open (optionally
    for ``email``), else None."""
    if not token or len(token) > 128:
        return None
    from models.pending_admins import (
        KIND_SPACE_INVITE,
        KIND_WORKSPACE_INVITE,
        STATUS_PENDING,
        PendingAdmins,
    )

    row = PendingAdmins.get_by_token(token)
    if row is None or row.status != STATUS_PENDING:
        return None
    if row.kind not in (KIND_WORKSPACE_INVITE, KIND_SPACE_INVITE):
        return None
    if row.expires_at is not None:
        exp = row.expires_at
        exp = exp.astimezone(timezone.utc).replace(tzinfo=None) if exp.tzinfo else exp
        if exp < datetime.utcnow():
            return None
    if email is not None and row.email.lower() != email.strip().lower():
        return None
    from services.auth.user_resolver import invite_authority_problem

    if invite_authority_problem(row):
        return None
    return row


def _needs_account(email: str) -> bool:
    """No admin row and no password yet for this address."""
    email = email.lower()
    return (
        AdminUsers.get_by_email(email) is None
        and LocalCredentials.get(f"bootstrap:{email}") is None
    )


def _credential_key(email: str) -> str:
    """Where this address's password lives: the admin id once the account
    exists, ``bootstrap:<email>`` before the first sign-in."""
    admin = AdminUsers.get_by_email(email)
    return admin.id if admin is not None else f"bootstrap:{email.lower()}"


def _render_authorize_form(
    *, params: dict, error: str | None = None, change_password_for: str | None = None,
    login_hint: str | None = None, invite: str | None = None,
    code_start_for: str | None = None, code_finish_for: str | None = None,
    code_purpose: str = "signup", code_notice: str | None = None, offer_reset: bool = False,
) -> HTMLResponse:
    """Render the local-issuer login form.

    Steps: sign in (default) · change a ``must_change`` password ·
    invitations: ask for an emailed code (``code_start_for``) · enter it
    with the new password (``code_finish_for``).

    All interpolated values are HTML-escaped (with quote=True so they're safe
    in attribute context). Format-validation in ``parse_authorize_request``
    already rejects malformed state/nonce/code_challenge before we reach this
    function — escaping here is the second-layer defense for values that pass
    format validation but contain attacker bytes (notably ``redirect_uri`` and
    ``scope``, where the allowlist lives in env config, not in the parser).
    """
    e = lambda v: html_escape(v or "", quote=True)  # noqa: E731
    min_len = min_password_length()
    signup = code_purpose == "signup"
    secondary = ""
    hidden = ""
    if code_start_for:
        title = "Create your account" if signup else "Choose a new password"
        action, button = _EMAIL_CODE_START, "Email me a code"
        fields = _EMAIL_CODE_START_FIELDS[code_purpose].format(email=e(code_start_for))
        hidden = f'<input type="hidden" name="purpose" value="{e(code_purpose)}">'
    elif code_finish_for:
        title = "Create your account" if signup else "Choose a new password"
        action = _EMAIL_CODE_FINISH
        button = "Create account and sign in" if signup else "Save password and sign in"
        fields = _EMAIL_CODE_FINISH_FIELDS.format(
            notice=e(code_notice or "We emailed you a 6-digit code. It works once and expires in 10 minutes."),
            email=e(code_finish_for), min_len=min_len,
            name_field=_NAME_FIELD if signup else "",
            password_label="Password" if signup else "New password",
        )
        hidden = f'<input type="hidden" name="purpose" value="{e(code_purpose)}">'
        secondary = (f'<button type="submit" class="secondary" formaction="{_EMAIL_CODE_START}" '
                     'formnovalidate>Send a new code</button>')
    elif change_password_for:
        title, action, button = "Choose a new password", "/api/auth/local/authorize", "Change password and sign in"
        fields = _CHANGE_PASSWORD_FIELDS.format(email=e(change_password_for), min_len=min_len)
    else:
        title, action, button = "Sign in", "/api/auth/local/authorize", "Sign in"
        fields = _SIGN_IN_FIELDS.format(email=e(login_hint))
        if offer_reset and invite:
            secondary = (f'<button type="submit" class="secondary" formaction="{_EMAIL_CODE_START}" '
                         'formnovalidate name="purpose" value="reset">Forgot your password?</button>')
    if invite and (code_start_for or code_finish_for or secondary):
        hidden += f'<input type="hidden" name="invite" value="{e(invite)}">'
    html = _AUTHORIZE_FORM_HTML.format(
        client_id=e(params.get("client_id")),
        redirect_uri=e(params.get("redirect_uri")),
        state=e(params.get("state")),
        nonce=e(params.get("nonce")),
        code_challenge=e(params.get("code_challenge")),
        code_challenge_method=e(params.get("code_challenge_method") or "S256"),
        scope=e(params.get("scope") or "openid email profile"),
        error_html=f'<p class="err">{e(error)}</p>' if error else "",
        title=title,
        button_label=button,
        form_action=action,
        extra_hidden=hidden,
        fields_html=fields,
        secondary_html=secondary,
    )
    from services.ui_csp import STATIC_PAGE_POLICY

    return HTMLResponse(html, headers={"Content-Security-Policy": STATIC_PAGE_POLICY})


def _4xx(message: str, status_code: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


def _check_authorize_form(request: Request, params: dict):
    """Validate the OAuth fields every form step carries. Raises FlowError."""
    authz = parse_authorize_request(
        client_id=params.get("client_id"),
        redirect_uri=params.get("redirect_uri"),
        state=params.get("state"),
        nonce=params.get("nonce"),
        code_challenge=params.get("code_challenge"),
        code_challenge_method=params.get("code_challenge_method"),
        response_type="code",
        scope=params.get("scope"),
    )
    check_client(
        authz,
        configured_client_id=configured_client_id(),
        allowed_redirect_uris=allowed_redirect_uris(request),
    )
    return authz


@router.get(
    "/api/auth/local/authorize",
    include_in_schema=False,
    dependencies=[Depends(rate_limit("local_authorize"))],
)
async def authorize_get(request: Request):
    """Render the login form. Validates query params first so a malformed link 400s early."""
    params = dict(request.query_params)
    try:
        authz = parse_authorize_request(
            client_id=params.get("client_id"),
            redirect_uri=params.get("redirect_uri"),
            state=params.get("state"),
            nonce=params.get("nonce"),
            code_challenge=params.get("code_challenge"),
            code_challenge_method=params.get("code_challenge_method"),
            response_type=params.get("response_type"),
            scope=params.get("scope"),
        )
        check_client(
            authz,
            configured_client_id=configured_client_id(),
            allowed_redirect_uris=allowed_redirect_uris(request),
        )
    except (InvalidAuthorizeRequest, UnknownClientError, InvalidRedirectUriError) as e:
        return _4xx(str(e))
    # Arrived from an invitation email: prefill the invited address, and
    # offer account creation (no account yet) or a password reset, both
    # through an emailed code.
    login_hint = (params.get("login_hint") or "")[:255] or None
    invite_token = params.get("invite")
    if invite_token:
        row = _open_invite(invite_token)
        if row is not None and _needs_account(row.email):
            return _render_authorize_form(params=params, code_start_for=row.email,
                                          code_purpose="signup", invite=invite_token)
        if row is not None:
            return _render_authorize_form(params=params, login_hint=row.email,
                                          invite=invite_token, offer_reset=True)
    return _render_authorize_form(params=params, login_hint=login_hint)


_CODE_FORM_LIMIT = rate_limit("local_signup")


@router.post(
    _EMAIL_CODE_START,
    include_in_schema=False,
    dependencies=[Depends(_CODE_FORM_LIMIT)],
)
async def email_code_start(
    request: Request,
    client_id: str = Form(...),
    redirect_uri: str = Form(...),
    state: str = Form(...),
    code_challenge: str = Form(...),
    code_challenge_method: str = Form("S256"),
    nonce: str | None = Form(None),
    scope: str = Form("openid email profile"),
    invite: str = Form(...),
):
    """Email a code to the invited address (invitations only). Whether it
    is for a new account or a new password follows from the address: no
    account yet → sign-up, otherwise → reset."""
    from services.auth import email_codes

    params = {"client_id": client_id, "redirect_uri": redirect_uri, "state": state, "nonce": nonce,
              "code_challenge": code_challenge, "code_challenge_method": code_challenge_method,
              "scope": scope}
    try:
        _check_authorize_form(request, params)
    except FlowError as e:
        return _4xx(str(e))
    row = _open_invite(invite)
    if row is None:
        audit("auth.local.email_code_failed", success=False, request=request,
              payload={"reason": "invalid_invite"})
        return _render_authorize_form(params=params, error=_INVALID_INVITE)
    email = row.email.lower()
    purpose = email_codes.PURPOSE_SIGNUP if _needs_account(email) else email_codes.PURPOSE_RESET
    result = email_codes.issue(purpose, email, invite_id=row.id)
    if result == email_codes.EMAIL_DISABLED:
        return _render_authorize_form(params=params, error=_EMAIL_OFF, code_start_for=email,
                                      code_purpose=purpose, invite=invite)
    if result == email_codes.SENT:
        audit("auth.local.email_code_sent", success=True, request=request,
              payload={"email": email, "purpose": purpose, "invite_id": row.id})
    notice = (
        f"We emailed a 6-digit code to {email}. It works once and expires in 10 minutes."
        if result == email_codes.SENT
        else f"We sent a code to {email} less than a minute ago. Check your inbox (and spam folder)."
    )
    return _render_authorize_form(params=params, code_finish_for=email, code_purpose=purpose,
                                  code_notice=notice, invite=invite)


@router.post(
    _EMAIL_CODE_FINISH,
    include_in_schema=False,
    dependencies=[Depends(_CODE_FORM_LIMIT)],
)
async def email_code_finish(
    request: Request,
    client_id: str = Form(...),
    redirect_uri: str = Form(...),
    state: str = Form(...),
    code_challenge: str = Form(...),
    code_challenge_method: str = Form("S256"),
    nonce: str | None = Form(None),
    scope: str = Form("openid email profile"),
    invite: str = Form(...),
    purpose: str = Form(...),
    code: str = Form(...),
    name: str | None = Form(None),
    new_password: str = Form(...),
    new_password_confirm: str = Form(...),
):
    """Check the emailed code, then set the password and sign in.

    Sign-up stores the password under ``bootstrap:<email>``; the first
    sign-in creates the admin row from the invitation and moves the
    credential onto it (``user_resolver._migrate_bootstrap_credential``).
    A reset replaces the password wherever it lives and ends existing
    sessions (refresh tokens issued before it are refused)."""
    from services.auth import email_codes

    params = {"client_id": client_id, "redirect_uri": redirect_uri, "state": state, "nonce": nonce,
              "code_challenge": code_challenge, "code_challenge_method": code_challenge_method,
              "scope": scope}
    try:
        authz = _check_authorize_form(request, params)
    except FlowError as e:
        return _4xx(str(e))
    row = _open_invite(invite)
    if row is None:
        audit("auth.local.email_code_failed", success=False, request=request,
              payload={"reason": "invalid_invite"})
        return _render_authorize_form(params=params, error=_INVALID_INVITE)
    email = row.email.lower()
    expected = email_codes.PURPOSE_SIGNUP if _needs_account(email) else email_codes.PURPOSE_RESET
    if purpose != expected:
        # The account was created (or removed) in between: start over.
        return _render_authorize_form(params=params, code_start_for=email, code_purpose=expected,
                                      invite=invite)
    problem = new_password_problem(new_password, new_password_confirm, current="")
    if problem:  # checked first so a typo doesn't use up the code
        return _render_authorize_form(params=params, error=problem, code_finish_for=email,
                                      code_purpose=purpose, invite=invite)
    if not email_codes.verify(purpose, email, code, invite_id=row.id):
        audit("auth.local.email_code_failed", success=False, request=request,
              payload={"email": email, "purpose": purpose, "reason": "bad_code"})
        return _render_authorize_form(params=params, error=_BAD_CODE, code_finish_for=email,
                                      code_purpose=purpose, invite=invite)

    admin = AdminUsers.get_by_email(email)
    if purpose == email_codes.PURPOSE_SIGNUP:
        LocalCredentials.upsert(f"bootstrap:{email}", hash_password(new_password), must_change=False)
        audit("auth.local.signup", success=True, request=request,
              payload={"email": email, "invite_id": row.id})
        token_name = " ".join((name or "").split())[:255] or None
    else:
        key = _credential_key(email)
        LocalCredentials.upsert(key, hash_password(new_password), must_change=False)
        audit("auth.local.password_reset", admin_id=admin.id if admin else None, success=True,
              request=request, payload={"email": email, "invite_id": row.id})
        token_name = admin.name if admin else None
    code_value = issue_code(
        code_store=get_code_store(),
        authz=authz,
        admin_id=email,  # ``sub`` is the lower-cased email (see authorize_post)
        email=admin.email if admin else email,
        email_verified=True,
        name=token_name,
    )
    redirect_url = f"{redirect_uri}?{urlencode({'code': code_value, 'state': state})}"
    return RedirectResponse(redirect_url, status_code=status.HTTP_302_FOUND)


@router.post(
    "/api/auth/local/authorize",
    include_in_schema=False,
    dependencies=[Depends(rate_limit("local_authorize"))],
)
async def authorize_post(
    request: Request,
    client_id: str = Form(...),
    redirect_uri: str = Form(...),
    state: str = Form(...),
    code_challenge: str = Form(...),
    code_challenge_method: str = Form("S256"),
    nonce: str | None = Form(None),
    scope: str = Form("openid email profile"),
    email: str = Form(...),
    password: str = Form(...),
    new_password: str | None = Form(None),
    new_password_confirm: str | None = Form(None),
):
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method,
        "scope": scope,
    }
    try:
        authz = parse_authorize_request(
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            nonce=nonce,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            response_type="code",
            scope=scope,
        )
        check_client(
            authz,
            configured_client_id=configured_client_id(),
            allowed_redirect_uris=allowed_redirect_uris(request),
        )
    except FlowError as e:
        return _4xx(str(e))

    # -------- credential check --------
    #
    # The JWT ``sub`` is always the lowercased email — stable across the
    # pre-activation and post-activation states so ``user_resolver`` matches
    # by ``(issuer, subject)`` consistently regardless of whether the
    # ``admin_user`` row has been created yet.
    #
    # The CREDENTIAL key (where we look up the password) does change:
    #   (a) pre-activation — keyed on ``bootstrap:<email>`` (seeded by main.py).
    #   (b) activated      — keyed on ``admin.id`` (migrated by user_resolver
    #                        the first time the activation flow runs).
    sub_for_token = email.lower()
    admin = AdminUsers.get_by_email(email)
    if admin is not None:
        credential_key = admin.id
        token_email = admin.email
        token_name = admin.name
        token_email_verified = True  # embedded issuer trusts the password gate
    else:
        from models.pending_admins import PendingAdmins
        pending = PendingAdmins.get_active_by_email(email)
        if pending is None:
            # S13: cost the same as a real password check, so response time
            # doesn't say which addresses have an account.
            verify_password(password, _dummy_password_hash())
            audit("auth.local.login_failed", success=False, request=request,
                  payload={"email": email.lower(), "reason": "unknown_account"})
            return _render_authorize_form(params=params, error="Invalid email or password")
        credential_key = f"bootstrap:{email.lower()}"
        token_email = pending.email
        token_name = None
        token_email_verified = True

    audit_admin_id = admin.id if admin is not None else None
    if LocalCredentials.is_locked(credential_key):
        audit("auth.local.login_blocked", admin_id=audit_admin_id, success=False, request=request,
              payload={"email": email.lower(), "reason": "locked"})
        return _render_authorize_form(
            params=params,
            error="Account is temporarily locked due to too many failed attempts. Try again later.",
        )

    pw_hash = LocalCredentials.get_password_hash(credential_key)
    if pw_hash is None or not verify_password(password, pw_hash):
        updated = LocalCredentials.record_failure(
            credential_key,
            lockout_threshold=lockout_threshold(),
            lockout_duration_seconds=lockout_duration_seconds(),
        )
        audit("auth.local.login_failed", admin_id=audit_admin_id, success=False, request=request,
              payload={"email": email.lower(), "reason": "bad_password"})
        if updated is not None and updated.failed_attempts == lockout_threshold():
            audit("auth.local.locked_out", admin_id=audit_admin_id, success=False, request=request,
                  payload={"email": email.lower(), "failed_attempts": updated.failed_attempts,
                           "locked_until": updated.locked_until.isoformat() if updated.locked_until else None})
        # On the change-password step, keep showing that step.
        change_for = email if new_password is not None else None
        return _render_authorize_form(params=params, error="Invalid email or password",
                                      change_password_for=change_for)

    # Opportunistic Argon2 parameter upgrade. If the stored hash uses
    # outdated cost parameters, transparently rehash on this successful
    # login so the next attempt verifies against the bumped values.
    if needs_rehash(pw_hash):
        try:
            LocalCredentials.rehash_password(credential_key, hash_password(password))
        except Exception:
            log.exception("opportunistic rehash failed for %s", credential_key)

    # ``must_change`` is enforced: the bootstrap-seeded credential (and any
    # credential an operator flags) can't be used to sign in until a new
    # password is chosen. The password was just verified, so show (or
    # process) the change-password step before issuing a code.
    cred = LocalCredentials.get(credential_key)
    if cred is not None and cred.must_change:
        LocalCredentials.record_success(credential_key)
        if new_password is None:
            return _render_authorize_form(params=params, change_password_for=email)
        problem = new_password_problem(new_password, new_password_confirm or "", current=password)
        if problem:
            return _render_authorize_form(params=params, error=problem, change_password_for=email)
        LocalCredentials.upsert(credential_key, hash_password(new_password), must_change=False)
        audit("auth.local.password_changed", admin_id=audit_admin_id, success=True, request=request,
              payload={"email": email.lower(), "reason": "must_change"})

    LocalCredentials.record_success(credential_key)

    code = issue_code(
        code_store=get_code_store(),
        authz=authz,
        admin_id=sub_for_token,
        email=token_email,
        email_verified=token_email_verified,
        name=token_name,
    )
    redirect_url = f"{redirect_uri}?{urlencode({'code': code, 'state': state})}"
    return RedirectResponse(redirect_url, status_code=status.HTTP_302_FOUND)



def _password_changed_since(email: str | None, auth_time: datetime | None) -> bool:
    """True when the password was set after this session signed in, so a
    password reset ends sessions that were already open."""
    if not email or auth_time is None:
        return False
    cred = LocalCredentials.get(_credential_key(email))
    if cred is None or cred.password_set_at is None:
        return False
    set_at = cred.password_set_at
    set_at = set_at.astimezone(timezone.utc).replace(tzinfo=None) if set_at.tzinfo else set_at
    started = auth_time.astimezone(timezone.utc).replace(tzinfo=None) if auth_time.tzinfo else auth_time
    # One second of slack: both are stamped within the same sign-in.
    return set_at > started + timedelta(seconds=1)


_DUMMY_HASH: str | None = None


def _dummy_password_hash() -> str:
    """A real Argon2 hash with the current parameters, made once."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
    return _DUMMY_HASH

# -------- token --------


def _mint_token_set(
    *,
    keystore,
    issuer: str,
    audience: str,
    admin_id: str,
    email: str,
    email_verified: bool,
    name: str | None,
    nonce: str | None,
    ttl: int,
) -> tuple[str, str]:
    """Mint access + id tokens for the given identity. Centralised so the
    initial ``authorization_code`` exchange and the ``refresh_token`` grant
    produce identical claims.
    """
    access = mint_access_token(
        keystore=keystore,
        issuer=issuer,
        audience=audience,
        subject=admin_id,
        email=email,
        email_verified=email_verified,
        ttl_seconds=ttl,
    )
    id_token = mint_id_token(
        keystore=keystore,
        issuer=issuer,
        audience=audience,
        subject=admin_id,
        email=email,
        email_verified=email_verified,
        nonce=nonce,
        ttl_seconds=ttl,
        name=name,
    )
    return access, id_token


@router.post(
    "/api/auth/local/token",
    include_in_schema=False,
    dependencies=[Depends(rate_limit("local_token"))],
)
async def token(
    request: Request,
    grant_type: str = Form(...),
    code: str | None = Form(None),
    redirect_uri: str | None = Form(None),
    code_verifier: str | None = Form(None),
    refresh_token: str | None = Form(None),
    client_id: str = Form(...),
    client_secret: str | None = Form(None),
    scope: str | None = Form(None),
):
    if client_id != configured_client_id():
        return _4xx("unknown client_id")

    keystore = get_keystore()
    issuer = issuer_url(None)
    audience = configured_audience()
    ttl = access_token_ttl_seconds()

    if grant_type == "authorization_code":
        if not code or not code_verifier or not redirect_uri:
            return _4xx("missing code, code_verifier, or redirect_uri")
        try:
            record = consume_code(
                code_store=get_code_store(),
                code=code,
                code_verifier=code_verifier,
                redirect_uri=redirect_uri,
            )
        except CodeExchangeError as e:
            return _4xx(str(e))

        access, id_token = _mint_token_set(
            keystore=keystore,
            issuer=issuer,
            audience=audience,
            admin_id=record.admin_id,
            email=record.email,
            email_verified=record.email_verified,
            name=record.name,
            nonce=record.nonce,
            ttl=ttl,
        )
        body: dict = {
            "access_token": access,
            "id_token": id_token,
            "token_type": "Bearer",
            "expires_in": ttl,
            "scope": record.scope,
        }
        # Mint a refresh_token only when the granted scope included
        # ``offline_access`` (OIDC §11). The BFF stores this opaque
        # token in the encrypted refresh cookie for silent renewal.
        if "offline_access" in (record.scope or "").split():
            body["refresh_token"] = issue_refresh_token(
                refresh_store=get_refresh_store(),
                admin_id=record.admin_id,
                email=record.email,
                email_verified=record.email_verified,
                name=record.name,
                scope=record.scope,
                ttl=timedelta(seconds=refresh_token_ttl_seconds()),
            )
        return JSONResponse(body)

    if grant_type == "refresh_token":
        if not refresh_token:
            return _4xx("missing refresh_token")
        try:
            record = consume_refresh_token(
                refresh_store=get_refresh_store(),
                refresh_token=refresh_token,
            )
        except CodeExchangeError as e:
            return _4xx(str(e))
        if _password_changed_since(record.email, record.auth_time or record.issued_at):
            audit("auth.local.refresh_refused", success=False,
                  payload={"email": (record.email or "").lower(), "reason": "password_changed"})
            return _4xx("invalid_grant: password changed; sign in again")

        # Single-use semantics: the consumed token is invalidated by
        # ``pop`` above. The response carries a freshly-minted
        # refresh_token so the BFF can roll the cookie forward without
        # losing the silent-renewal chain.
        access, id_token = _mint_token_set(
            keystore=keystore,
            issuer=issuer,
            audience=audience,
            admin_id=record.admin_id,
            email=record.email,
            email_verified=record.email_verified,
            name=record.name,
            nonce=None,
            ttl=ttl,
        )
        new_refresh_token = issue_refresh_token(
            refresh_store=get_refresh_store(),
            admin_id=record.admin_id,
            email=record.email,
            email_verified=record.email_verified,
            name=record.name,
            scope=record.scope,
            ttl=timedelta(seconds=refresh_token_ttl_seconds()),
            auth_time=record.auth_time or record.issued_at,
        )
        return JSONResponse(
            {
                "access_token": access,
                "id_token": id_token,
                "token_type": "Bearer",
                "expires_in": ttl,
                "scope": record.scope,
                "refresh_token": new_refresh_token,
            }
        )

    return _4xx(f"unsupported grant_type: {grant_type!r}")


# -------- logout --------


@router.post("/api/auth/local/logout", include_in_schema=False)
async def logout(refresh_token: str | None = Form(None)) -> JSONResponse:
    """Issuer-side logout.

    For Phase 11's stateless access tokens this is a no-op; the BFF
    clears the session cookies on its end. If a ``refresh_token`` is
    provided (BFF logout passes it back so we can revoke at the IdP),
    we drop it from the refresh store so a stolen-token replay after
    logout fails.
    """
    if refresh_token:
        get_refresh_store().revoke(refresh_token)
    return JSONResponse({"ok": True})


@router.get("/api/auth/local/logout", include_in_schema=False)
async def end_session(
    request: Request,
    post_logout_redirect_uri: str | None = None,
) -> RedirectResponse:
    """Browser end-session (RP-initiated logout).

    The admin UI navigates here after ``POST /api/admin/auth/logout``
    has already cleared its cookies and revoked the refresh token. The
    issuer keeps no sign-in session of its own, so there is nothing
    more to end: send the browser back. Only to an origin we'd also
    accept as a login ``redirect_uri`` — anything else (an open
    redirect) goes to the sign-in page instead.
    """
    return RedirectResponse(_post_logout_target(request, post_logout_redirect_uri), status_code=302)


def _origin(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}".lower()


def _post_logout_target(request: Request, requested: str | None) -> str:
    fallback = f"{issuer_url(request)}/login"
    if not requested:
        return fallback
    origin = _origin(requested)
    allowed = {_origin(u) for u in allowed_redirect_uris(request)}
    allowed.add(_origin(issuer_url(request)))
    allowed.discard(None)
    return requested if origin and origin in allowed else fallback
