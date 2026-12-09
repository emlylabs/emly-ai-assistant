"""``admin_email_code`` — one-time codes for the built-in sign-in page.

Storage only; issuing, hashing and emailing live in
``services.auth.email_codes``. The attempt counter and single use are
conditional UPDATE/DELETE statements, so concurrent requests can't race
past them (same pattern as ``models.otp_auth``).
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from peewee import CharField, DateTimeField, DoesNotExist, IntegerField, Model

from db.db import DB


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


class AdminEmailCode(Model):
    id = CharField(max_length=64, primary_key=True)
    purpose = CharField(max_length=16)
    email = CharField(max_length=255)
    code_hash = CharField(max_length=128)
    invite_id = CharField(max_length=64, null=True)
    attempts = IntegerField(default=0)
    created_at = DateTimeField()
    expires_at = DateTimeField()

    class Meta:
        database = DB
        table_name = "admin_email_code"
        indexes = ((("purpose", "email"), True),)


@dataclass(frozen=True)
class EmailCodeRow:
    id: str
    purpose: str
    email: str
    code_hash: str
    invite_id: Optional[str]
    attempts: int
    created_at: datetime
    expires_at: datetime


def _row(r: AdminEmailCode) -> EmailCodeRow:
    return EmailCodeRow(
        id=r.id, purpose=r.purpose, email=r.email, code_hash=r.code_hash,
        invite_id=r.invite_id, attempts=r.attempts or 0,
        created_at=_naive(r.created_at), expires_at=_naive(r.expires_at),
    )


class AdminEmailCodesTable:
    def __init__(self, db):
        self.db = db
        self.db.create_tables([AdminEmailCode])

    def get(self, purpose: str, email: str) -> Optional[EmailCodeRow]:
        try:
            return _row(AdminEmailCode.get(
                (AdminEmailCode.purpose == purpose) & (AdminEmailCode.email == email.lower())))
        except DoesNotExist:
            return None

    def replace(self, *, purpose: str, email: str, code_hash: str, expires_at: datetime,
                invite_id: Optional[str]) -> EmailCodeRow:
        """Issue a code, replacing any outstanding one for ``(purpose, email)``."""
        email = email.lower()
        with self.db.atomic():
            AdminEmailCode.delete().where(
                (AdminEmailCode.purpose == purpose) & (AdminEmailCode.email == email)).execute()
            row_id = f"aec-{uuid.uuid4()}"
            AdminEmailCode.create(
                id=row_id, purpose=purpose, email=email, code_hash=code_hash,
                invite_id=invite_id, attempts=0, created_at=_utcnow(), expires_at=expires_at,
            )
        return _row(AdminEmailCode.get(AdminEmailCode.id == row_id))

    def claim_attempt(self, row_id: str, max_attempts: int) -> bool:
        """Use one attempt; False once ``max_attempts`` are spent."""
        return (
            AdminEmailCode.update(attempts=AdminEmailCode.attempts + 1)
            .where((AdminEmailCode.id == row_id) & (AdminEmailCode.attempts < max_attempts))
            .execute()
        ) == 1

    def delete_by_id(self, row_id: str) -> bool:
        """True only for the request that actually removed the row (single use)."""
        return AdminEmailCode.delete().where(AdminEmailCode.id == row_id).execute() == 1

    def delete_for_email(self, email: str) -> int:
        return AdminEmailCode.delete().where(AdminEmailCode.email == email.lower()).execute()

    def purge_expired(self) -> int:
        return AdminEmailCode.delete().where(AdminEmailCode.expires_at < _utcnow()).execute()


AdminEmailCodes = AdminEmailCodesTable(DB)
