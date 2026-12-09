"""Peewee migration -- 017_admin_email_codes.py

One-time codes emailed by the built-in sign-in page, so an invited person
proves they read the invited inbox before an account or password is set:

* ``purpose='signup'`` — creating the account for an invitation.
* ``purpose='reset'``  — choosing a new password while an invitation is open.

One row per ``(purpose, email)``. Only an HMAC of the code is stored
(``services.auth.email_codes``); rows are deleted on use, after too many
attempts, or once expired.
"""
import peewee as pw
from peewee_migrate import Migrator


def migrate(migrator: Migrator, database: pw.Database, *, fake=False):
    migrator.sql(
        'CREATE TABLE IF NOT EXISTS "admin_email_code" ('
        '"id" VARCHAR(64) NOT NULL PRIMARY KEY, '
        '"purpose" VARCHAR(16) NOT NULL, '
        '"email" VARCHAR(255) NOT NULL, '
        '"code_hash" VARCHAR(128) NOT NULL, '
        '"invite_id" VARCHAR(64), '
        '"attempts" INTEGER NOT NULL DEFAULT 0, '
        '"created_at" TIMESTAMP NOT NULL, '
        '"expires_at" TIMESTAMP NOT NULL)'
    )
    migrator.sql(
        'CREATE UNIQUE INDEX IF NOT EXISTS "admin_email_code_purpose_email" '
        'ON "admin_email_code" ("purpose", "email")'
    )


def rollback(migrator: Migrator, database: pw.Database, *, fake=False):
    migrator.sql('DROP TABLE IF EXISTS "admin_email_code"')
