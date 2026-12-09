"""Emailed one-time codes for the built-in sign-in page, and cleanup of
passwords set for invitations that are gone.

Why: an invitation link (``/accept-invite?token=…``) can be seen by more
people than the invitee (inviters, Workspace Admins, forwarded mail,
access logs). On its own it must not be enough to set the invitee's
password. Creating the account, or choosing a new password, therefore
needs a 6-digit code sent to the invited address: whoever types it reads
that inbox. The code travels only by email and in a POST body, never in
a URL.

* ``purpose='signup'``: no account yet for the invited address.
* ``purpose='reset'``:  the address has a password but its owner can't
  sign in (forgotten, or set by someone else before codes existed).

A code is bound to the invitation it was issued for, lasts
``CODE_TTL``, allows ``MAX_ATTEMPTS`` tries, and is single use. Only an
HMAC is stored; the plaintext reaches the email job through the
in-memory job store, as widget OTPs do.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import logging
import secrets
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

from models.admin_email_codes import AdminEmailCodes

log = logging.getLogger(__name__)

PURPOSE_SIGNUP = "signup"
PURPOSE_RESET = "reset"
PURPOSES = (PURPOSE_SIGNUP, PURPOSE_RESET)

CODE_TTL = timedelta(minutes=10)
MAX_ATTEMPTS = 5
# A new code isn't mailed more often than this per (purpose, address),
# so the page can't be used to flood someone's inbox.
RESEND_AFTER = timedelta(seconds=60)

# issue() results
SENT = "sent"
RECENT = "recent"
EMAIL_DISABLED = "email_disabled"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def generate_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_code(purpose: str, email: str, code: str) -> str:
    from services.secrets import derive_key

    key = derive_key("admin-email-code-v1")
    msg = f"{purpose}\x00{email.lower()}\x00{code}".encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def normalize_code(value: Optional[str]) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())[:6]


def issue(purpose: str, email: str, *, invite_id: str) -> str:
    """Email a fresh code for ``(purpose, email)``. Returns ``SENT``,
    ``RECENT`` (one went out under ``RESEND_AFTER`` ago for the same
    invitation and is still valid; nothing sent) or ``EMAIL_DISABLED``."""
    from services.email_service import email_enabled

    if purpose not in PURPOSES:
        raise ValueError(purpose)
    if not email_enabled():
        return EMAIL_DISABLED
    email = email.strip().lower()
    now = _now()
    existing = AdminEmailCodes.get(purpose, email)
    if (existing is not None and existing.invite_id == invite_id and existing.expires_at > now
            and now - existing.created_at < RESEND_AFTER):
        return RECENT
    code = generate_code()
    row = AdminEmailCodes.replace(purpose=purpose, email=email, code_hash=hash_code(purpose, email, code),
                                  expires_at=now + CODE_TTL, invite_id=invite_id)
    from services.scheduler import EPHEMERAL_JOBSTORE, scheduler

    # Grace for a busy scheduler: by default a job more than 1 s late is
    # dropped, and the code would never arrive. Past its TTL it's useless.
    scheduler.add_job(send_code_email, args=[purpose, email, code, row.id], jobstore=EPHEMERAL_JOBSTORE,
                      misfire_grace_time=int(CODE_TTL.total_seconds()))
    return SENT


def verify(purpose: str, email: str, code: str, *, invite_id: str) -> bool:
    """Check a submitted code. Each call spends one attempt; the code is
    deleted on success, after ``MAX_ATTEMPTS``, or once expired."""
    email = email.strip().lower()
    row = AdminEmailCodes.get(purpose, email)
    if row is None:
        return False
    if row.expires_at is None or _now() >= row.expires_at:
        AdminEmailCodes.delete_by_id(row.id)
        return False
    if not AdminEmailCodes.claim_attempt(row.id, MAX_ATTEMPTS):
        AdminEmailCodes.delete_by_id(row.id)
        return False
    ok = hmac.compare_digest(row.code_hash, hash_code(purpose, email, normalize_code(code)))
    if not ok or row.invite_id != invite_id:
        if row.attempts + 1 >= MAX_ATTEMPTS:
            AdminEmailCodes.delete_by_id(row.id)
        return False
    return AdminEmailCodes.delete_by_id(row.id)


_SUBJECTS = {
    PURPOSE_SIGNUP: "Your Emly Labs code to create your account",
    PURPOSE_RESET: "Your Emly Labs code to choose a new password",
}
_INTROS = {
    PURPOSE_SIGNUP: "Use this code to finish creating your Emly Labs account.",
    PURPOSE_RESET: "Use this code to choose a new password for your Emly Labs account.",
}


def send_code_email(purpose: str, email: str, code: str, ref: str) -> None:
    """Scheduler job (in-memory store). Never logs the code or address."""
    from config import EMAIL_FROM, EMAIL_PASSWORD, EMAIL_PORT, EMAIL_SERVER, EMAIL_USER
    from services.email_service import EmailSender

    minutes = int(CODE_TTL.total_seconds() // 60)
    body = (
        "<div style=\"font-family:sans-serif;font-size:15px;line-height:1.5\">"
        f"<p>{html.escape(_INTROS[purpose])}</p>"
        f"<p style=\"font-size:28px;letter-spacing:6px;font-weight:bold\">{html.escape(code)}</p>"
        f"<p>It expires in {minutes} minutes and works once. If you didn't ask for it, "
        "ignore this email: nothing changes without the code.</p></div>"
    )
    msg = MIMEMultipart("alternative")
    msg["Subject"] = _SUBJECTS[purpose]
    msg["From"] = EMAIL_FROM
    msg["To"] = email
    msg.attach(MIMEText(body, "html"))
    try:
        EmailSender(smtp_server=EMAIL_SERVER, port=EMAIL_PORT, username=EMAIL_USER,
                    password=EMAIL_PASSWORD).send_email(msg)
        log.info("admin email code sent purpose=%s ref=%s", purpose, ref)
    except Exception as exc:
        log.error("admin email code send failed purpose=%s ref=%s: %s", purpose, ref, type(exc).__name__)


# ---------------------------------------------------------------------------
# Passwords left behind by invitations that ended
# ---------------------------------------------------------------------------

BOOTSTRAP_PREFIX = "bootstrap:"


def remove_orphan_signup_credential(email: str, *, reason: str) -> bool:
    """Delete the ``bootstrap:<email>`` password when nothing can use it
    any more: no account and no open invitation for the address. Not for
    the configured superadmin, whose first password is seeded that way.
    Returns True when a password was removed."""
    from models.admin_users import AdminUsers
    from models.local_credentials import LocalCredentials
    from models.pending_admins import PendingAdmins
    from services.auth.bootstrap import bootstrap_superadmin_email

    email = (email or "").strip().lower()
    if not email or email == bootstrap_superadmin_email():
        return False
    if AdminUsers.get_by_email(email) is not None:
        return False
    if PendingAdmins.list_pending_for_email(email):
        return False
    AdminEmailCodes.delete_for_email(email)
    removed = LocalCredentials.delete(f"{BOOTSTRAP_PREFIX}{email}")
    if removed:
        from services.audit import audit

        audit("auth.local.signup_credential_removed", target_type="local_credential",
              payload={"email": email, "reason": reason})
        log.info("removed unused signup password reason=%s", reason)
    return removed


def sweep_orphan_signup_credentials() -> int:
    """Remove every unused signup password (after invitations expire)."""
    from models.local_credentials import LocalCredentials

    n = 0
    for cred in LocalCredentials.list_all():
        if cred.admin_id.startswith(BOOTSTRAP_PREFIX):
            if remove_orphan_signup_credential(cred.admin_id[len(BOOTSTRAP_PREFIX):], reason="invite_ended"):
                n += 1
    AdminEmailCodes.purge_expired()
    return n
