"""resolve_or_create_admin — the seam between OIDC identity and our admin table.

Called from the FastAPI dependency after ``OidcProvider.verify_token`` returns
a ``Principal``. The resolver:

1. Looks up by ``(issuer, subject)``. If found, syncs ``email`` / ``name``
   (writing only when they changed) and returns. ``last_login_at`` is set
   only when ``record_login=True``: the sign-in callback, not every API
   request (G13f: that was a database write per request, and the admin UI
   labels the value "Last sign-in").
2. Looks up by ``email``. If found AND ``(issuer, subject)`` differ from the
   token, the call is refused **by default**: this is the email-takeover guard.
   Operators flip ``AUTH_ALLOW_EMAIL_RELINK=true`` for planned migration windows.
   One case relinks by itself: the built-in issuer moved (``APP_BASE_URL``
   changed, e.g. a restore at a new address). See ``_built_in_issuer_moved``.
3. Else looks for a ``pending_admin`` row matching the email. If present and
   not consumed/expired, consumes it: creates the ``admin_user`` with
   ``is_superadmin`` and ``bot_assignments`` from the row, links the OIDC
   identity, applies memberships.
4. Else refuses with ``admin_not_provisioned`` so the UI can route to a
   "Request access" page.

We do not gate on the ``email_verified`` claim. Successful OIDC sign-in is
treated as proof the user controls the address — see ``OidcProvider`` for the
rationale. ``Principal.email_verified`` is therefore always ``True`` for OIDC
logins and the value is persisted as such.

Wrapped in ``DB.atomic()`` to make first-login double-insert races deterministic.
"""

from __future__ import annotations

import logging
import os
import uuid

from db.db import DB
from models.admin_bot_memberships import AdminBotMemberships, GRANTABLE_ROLES, ROLES
from models.admin_users import AdminUserModel, AdminUsers
from models.bots import Bots
from models.pending_admins import KIND_SUPERADMIN_LEGACY, KIND_WORKSPACE_INVITE, PendingAdmins
from models.workspaces import WORKSPACE_ROLES, WS_ROLE_ADMIN, WS_ROLE_MEMBER, Workspaces
from services.auth.base import AuthError, Principal

log = logging.getLogger(__name__)


class AdminNotProvisioned(AuthError):
    """No matching admin and no pending invite — the IdP authenticated but we
    have no record authorising this user."""


class EmailLinkedToOtherProvider(AuthError):
    """The email exists under a different ``(issuer, subject)`` and relink is
    disabled. Refuses by default to prevent silent account takeover."""


class EmailNotVerified(AuthError):
    """IdP returned ``email_verified=false``. Activating a new admin row from
    an unverified email is unsafe — anyone who can sign up at the IdP with an
    invitee's address would inherit the admin row."""


def _built_in_issuer_moved(principal: Principal, row) -> bool:
    """True when this sign-in came from the built-in issuer and ``row`` was
    linked by a built-in issuer at another address.

    The built-in issuer's ``iss`` is ``APP_BASE_URL``, so restoring a
    backup at a new address (a recovery site, a test restore, a move)
    left every admin linked to the old one: "uses a different sign-in
    method" for all of them (found in the G8b restore drill). Relinking
    here is safe: the built-in issuer only signs a token after checking
    the password stored for this very row, and its ``sub`` is the row's
    lower-cased email. A row linked to an external IdP (opaque ``sub``)
    or without a built-in password never matches, so it can't be moved
    between providers this way."""
    from models.local_credentials import LocalCredentials
    from services.auth.factory import issuer_is_embedded

    email = (row.email or "").lower()
    return (
        issuer_is_embedded()
        and principal.subject == email
        and (row.subject or "") == email
        and LocalCredentials.get(row.id) is not None
    )


def _allow_email_relink() -> bool:
    return os.environ.get("AUTH_ALLOW_EMAIL_RELINK", "").strip().lower() in ("1", "true", "yes", "on")


def _generate_admin_id() -> str:
    return f"adm-{uuid.uuid4()}"


def grant_bot_admin(admin_id: str, bot, role: str = "admin", *, created_by: str | None = None) -> None:
    """Grant a bot-level role and the ``member`` workspace row it needs.
    Never downgrades an existing grant; ``owner`` is retired → ``admin``."""
    if role == "owner":
        role = "admin"
    if role not in GRANTABLE_ROLES:
        raise ValueError(f"unknown bot role: {role}")
    if bot.workspace_id:
        Workspaces.add_member(admin_id, bot.workspace_id, WS_ROLE_MEMBER, created_by=created_by)
    existing = AdminBotMemberships.get(admin_id, bot.id)
    if existing is not None:
        if existing.role == "viewer" and role == "admin":
            AdminBotMemberships.update_role(admin_id, bot.id, role)
        return
    AdminBotMemberships.grant(f"mbr-{uuid.uuid4()}", admin_id, bot.id, role)


def apply_workspace_invite(admin_id: str, pending) -> None:
    """Accept a ``workspace_invite`` row: workspace membership, then the
    Bot Admin grants (bots must still be live and in that workspace)."""
    ws_id = pending.target_workspace_id
    role = pending.workspace_role if pending.workspace_role in WORKSPACE_ROLES else WS_ROLE_MEMBER
    Workspaces.add_member(admin_id, ws_id, role, created_by=pending.invited_by)
    if role == WS_ROLE_ADMIN:
        return
    for entry in pending.bot_assignments or []:
        bot = Bots.get_by_id(entry.get("bot_id") or "")
        if bot is None or bot.is_deleted or bot.workspace_id != ws_id:
            log.warning("Skipping invite bot grant %r: bot gone or moved", entry)
            continue
        grant_bot_admin(admin_id, bot, entry.get("role") or "admin", created_by=pending.invited_by)


def _apply_pending_assignments(admin_id: str, assignments: list[dict]) -> None:
    for entry in assignments:
        bot_id = entry.get("bot_id")
        role = entry.get("role", "viewer")
        if not bot_id or role not in ROLES:
            log.warning("Skipping invalid pending bot assignment: %r", entry)
            continue
        bot = Bots.get_by_id(bot_id)
        if bot is None or getattr(bot, "is_deleted", False):
            log.warning("Skipping pending bot assignment for missing or deleted bot %s", bot_id)
            continue
        if bot.workspace_id:
            Workspaces.add_member(admin_id, bot.workspace_id, WS_ROLE_MEMBER)
        if role == "owner":
            role = "admin"
        existing = AdminBotMemberships.get(admin_id, bot_id)
        if existing is not None:
            # Already a member — accept may have happened from a stale
            # token, or the resolver re-applied a legacy invite. Leave
            # the existing role intact.
            continue
        membership_id = f"mbr-{uuid.uuid4()}"
        try:
            AdminBotMemberships.grant(membership_id, admin_id, bot_id, role)
        except Exception:
            log.exception(
                "Failed to apply pending bot assignment admin=%s bot=%s role=%s",
                admin_id, bot_id, role,
            )


def invite_authority_problem(pending) -> str | None:
    """Why an invite may no longer be honoured, or None (S20).

    An invite carries its inviter's authority at the time it was sent. At
    acceptance the inviter must still hold it: not deleted or deactivated,
    a superadmin for a superadmin invite, and an owner (or superadmin) of
    every bot it grants. A space invite whose bot was deleted is void; a
    legacy multi-bot invite just skips that grant. Invites with no inviter
    come from the bootstrap."""

    from services.authz import is_workspace_admin

    inviter = None
    if pending.invited_by:
        inviter = AdminUsers.get_by_id(pending.invited_by)
        if inviter is None or not inviter.is_active:
            return "inviter_gone"
        if pending.is_superadmin:
            # Superadmin comes from bootstrap config only; no invite grants it.
            return "superadmin_not_invitable"
    if pending.kind == KIND_WORKSPACE_INVITE:
        ws = Workspaces.get(pending.target_workspace_id or "")
        if ws is None:
            return "workspace_gone"
        if inviter is not None and not inviter.is_superadmin:
            # Only the superadmin invites Workspace Admins; a Workspace
            # Admin invites Bot Admins into their own workspace.
            if pending.workspace_role == WS_ROLE_ADMIN:
                return "inviter_not_superadmin"
            if not is_workspace_admin(inviter, ws.id):
                return "inviter_not_workspace_admin"
        if pending.workspace_role != WS_ROLE_ADMIN:
            live = [
                b for b in (Bots.get_by_id(e.get("bot_id") or "") for e in pending.bot_assignments or [])
                if b is not None and not b.is_deleted and b.workspace_id == ws.id
            ]
            if not live:
                return "bot_gone"
        return None
    for entry in pending.bot_assignments or []:
        bot = Bots.get_by_id(entry.get("bot_id") or "")
        if bot is None or getattr(bot, "is_deleted", False):
            if pending.kind == KIND_SUPERADMIN_LEGACY:
                continue  # that grant is skipped; the rest still apply
            return "bot_gone"
        if inviter is not None and not is_workspace_admin(inviter, bot.workspace_id):
            return "inviter_not_owner"
    return None


def _email_to_sync(existing: AdminUserModel, principal: Principal) -> str | None:
    """The IdP email to store on an already-linked admin, or None to keep
    the stored one (S6).

    Invites are matched on the admin's stored email, so a linked identity
    may take a new address only under the same rule a new admin gets
    (step 3): the IdP reports it verified. It may never take an address
    another admin already has (that also used to fail every request with a
    unique-constraint error)."""
    new = principal.email.lower() if principal.email else None
    if new is None or new == (existing.email or "").lower():
        return None
    if not principal.email_verified:
        log.warning("Not updating email for admin %s: the IdP reports the new address unverified",
                    existing.id)
        return None
    other = AdminUsers.get_by_email(new)
    if other is not None and other.id != existing.id:
        log.warning("Not updating email for admin %s: the new address belongs to admin %s",
                    existing.id, other.id)
        return None
    return new


def resolve_or_create_admin(principal: Principal, *, record_login: bool = True) -> AdminUserModel:
    """Map an authenticated ``Principal`` to a row in ``admin_user``.

    Raises:
        ``EmailLinkedToOtherProvider`` — email exists under a different IdP and
            ``AUTH_ALLOW_EMAIL_RELINK`` is not set.
        ``AdminNotProvisioned`` — no existing admin and no pending invite.
    """
    with DB.atomic():
        # 1) Existing OIDC link.
        existing = AdminUsers.get_by_issuer_subject(principal.issuer, principal.subject)
        if existing is not None:
            synced_email = _email_to_sync(existing, principal)
            if record_login:
                AdminUsers.touch_login(existing.id, email=synced_email, name=principal.name)
                return _refetch(existing.id)
            email = synced_email
            changed = {}
            if email is not None and email != (existing.email or ""):
                changed["email"] = email
            if principal.name is not None and principal.name != existing.name:
                changed["name"] = principal.name
            if changed:
                AdminUsers.sync_profile(existing.id, **changed)
            return _refetch(existing.id)

        # 2) Email already belongs to a different IdP link.
        by_email = AdminUsers.get_by_email(principal.email)
        if by_email is not None:
            existing_issuer = by_email.issuer
            existing_subject = by_email.subject
            different_link = (
                existing_issuer is not None
                and existing_subject is not None
                and (existing_issuer != principal.issuer or existing_subject != principal.subject)
            )
            moved = different_link and _built_in_issuer_moved(principal, by_email)
            if different_link and not moved and not _allow_email_relink():
                log.warning(
                    "Refusing email-relink for admin %s: existing issuer=%s subject=%s, "
                    "incoming issuer=%s subject=%s. Set AUTH_ALLOW_EMAIL_RELINK=true to override.",
                    by_email.id, existing_issuer, existing_subject,
                    principal.issuer, principal.subject,
                )
                raise EmailLinkedToOtherProvider(
                    "email is in use by an account linked to a different identity provider"
                )
            # Either no prior link (admin pre-provisioned for the embedded
            # issuer or by pending-activation in a previous flow), or relink
            # is explicitly allowed. Either way, link this row.
            AdminUsers.link_to_idp(
                by_email.id,
                issuer=principal.issuer,
                subject=principal.subject,
                email_verified=principal.email_verified,
                name=principal.name,
            )
            AdminUsers.touch_login(by_email.id, email=principal.email, name=principal.name)
            log.info("Linked admin %s to issuer=%s subject=%s", by_email.id, principal.issuer, principal.subject)
            try:
                from services.audit import audit
                audit(
                    "admin.relinked",
                    admin_id=by_email.id,
                    target_type="admin",
                    target_id=by_email.id,
                    payload={
                        "from_issuer": existing_issuer,
                        "from_subject": existing_subject,
                        "to_issuer": principal.issuer,
                        "to_subject": principal.subject,
                        "reason": ("built_in_issuer_moved" if moved
                                   else "relink_allowed" if different_link else "first_link"),
                    },
                )
            except Exception:
                pass
            return _refetch(by_email.id)

        # 3) First-time signup via pending invite.
        #
        # Two invite kinds coexist on ``pending_admin``:
        # * ``superadmin_legacy`` — applied silently on first login, the
        #   legacy "platform invite" path. Used by the bootstrap admin
        #   and by superadmins staging multi-bot grants.
        # * ``space_invite`` — accepted/rejected explicitly via the
        #   ``/accept-invite`` page. The resolver does NOT consume these
        #   here; it just records that they exist so the callback can
        #   route the user to the picker.
        all_pending = []
        for pending in PendingAdmins.list_pending_for_email(principal.email):
            problem = invite_authority_problem(pending)
            if problem:
                log.warning("Revoking invite %s at sign-in: %s", pending.id, problem)
                PendingAdmins.mark_revoked(pending.id, None)
                continue
            all_pending.append(pending)
        legacy_pending = [p for p in all_pending if p.kind == KIND_SUPERADMIN_LEGACY]
        space_invites = [p for p in all_pending if p.kind != KIND_SUPERADMIN_LEGACY]

        if not all_pending:
            # 4) Authenticated stranger — no invite, no admin, refuse.
            log.info(
                "Refusing login for issuer=%s subject=%s: no existing admin and no pending invite",
                principal.issuer, principal.subject,
            )
            raise AdminNotProvisioned("admin_not_provisioned")

        # Don't create the admin row off an unverified email.
        # The embedded issuer always emits email_verified=True; for
        # external IdPs the operator can opt back in to the legacy
        # trust-unconditionally posture via
        # ``AUTH_OIDC_TRUST_EMAIL_UNCONDITIONALLY=true``.
        if not principal.email_verified:
            log.warning(
                "Refusing to activate pending invite for issuer=%s subject=%s: IdP reports "
                "email_verified=false",
                principal.issuer, principal.subject,
            )
            raise EmailNotVerified("email_not_verified")

        # The bootstrap row (no inviter) is the only way to become the
        # superadmin, and only while there is none (single superadmin).
        becomes_superadmin = _is_bootstrap_superadmin(principal.email, legacy_pending)

        admin_id = _generate_admin_id()
        AdminUsers.insert(
            id=admin_id,
            email=principal.email,
            password_hash="",  # OIDC-only; legacy login rejects empty hashes
            is_active=True,
            issuer=principal.issuer,
            subject=principal.subject,
            email_verified=principal.email_verified,
            is_superadmin=becomes_superadmin,
            name=principal.name,
        )
        AdminUsers.touch_login(admin_id, email=principal.email, name=principal.name)

        for pending in legacy_pending:
            _apply_pending_assignments(admin_id, pending.bot_assignments)
            PendingAdmins.mark_accepted(pending.id, admin_id)
        _migrate_bootstrap_credential(principal.email, admin_id)
        log.info(
            "Activated admin %s (superadmin=%s, %d legacy + %d space invites)",
            admin_id, becomes_superadmin,
            len(legacy_pending), len(space_invites),
        )
        try:
            from services.audit import audit
            audit(
                "admin.created_from_pending",
                admin_id=admin_id,
                target_type="admin",
                target_id=admin_id,
                payload={
                    "email": principal.email,
                    "issuer": principal.issuer,
                    "is_superadmin": becomes_superadmin,
                    "legacy_assignments": sum(
                        len(p.bot_assignments) for p in legacy_pending
                    ),
                    "space_invites_pending": len(space_invites),
                },
            )
        except Exception:
            pass
        return _refetch(admin_id)


def _is_bootstrap_superadmin(email: str, legacy_pending) -> bool:
    from services.auth.bootstrap import bootstrap_superadmin_email

    if not any(p.is_superadmin and not p.invited_by for p in legacy_pending):
        return False
    configured = bootstrap_superadmin_email()
    if configured and configured != (email or "").lower():
        return False
    return AdminUsers.count_superadmins_active() == 0


def _refetch(admin_id: str) -> AdminUserModel:
    """Return the freshest projection of the row after our writes."""
    fresh = AdminUsers.get_by_id(admin_id)
    if fresh is None:
        # Should be unreachable inside the same transaction; defensive only.
        raise RuntimeError(f"admin {admin_id} disappeared after write")
    return fresh


def _migrate_bootstrap_credential(email: str, admin_id: str) -> None:
    """Move the bootstrap-time ``local_credential`` from ``bootstrap:<email>``
    to the newly-minted ``admin_id``.

    The bootstrap flow seeds a credential keyed on the email sentinel before
    the admin row exists; activation copies that credential under the real
    admin_id so subsequent logins authenticate against ``admin.id``.

    No-op if the embedded issuer is disabled or no sentinel credential exists.
    """
    sentinel_id = f"bootstrap:{email.lower()}"
    try:
        from models.local_credentials import LocalCredentials
    except Exception:
        return

    sentinel_hash = LocalCredentials.get_password_hash(sentinel_id)
    if sentinel_hash is None:
        return
    sentinel_row = LocalCredentials.get(sentinel_id)
    LocalCredentials.upsert(
        admin_id=admin_id,
        password_hash=sentinel_hash,
        must_change=sentinel_row.must_change if sentinel_row is not None else False,
        # A move, not a new password: keep the time so sessions survive.
        password_set_at=sentinel_row.password_set_at if sentinel_row is not None else None,
    )
    LocalCredentials.delete(sentinel_id)
    log.info("Migrated bootstrap credential onto admin_id=%s", admin_id)
    # The generated temporary password (if any) has now been used to sign in;
    # the plaintext copy on disk is no longer needed.
    from services.auth.bootstrap import remove_bootstrap_password_file

    remove_bootstrap_password_file()
