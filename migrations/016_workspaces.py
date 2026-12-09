"""Peewee migration -- 016_workspaces.py

Multi-workspace support (see ``docs/plans/workspaces-and-roles.md``).

* ``workspace`` — a named container for bots and templates.
* ``workspace_membership`` — ``(admin, workspace, role)``. ``role='admin'``
  is a Workspace Admin (full control of the workspace); ``role='member'``
  only reaches the bots granted in ``admin_bot_membership`` (Bot Admin).
* ``bots.workspace_id`` and ``workspace_bot_templates.workspace_id``
  (templates: NULL = global, superadmin-managed).
* ``pending_admin.target_workspace_id`` / ``workspace_role`` for
  workspace invitations.

Backfill: everything existing moves into a fixed ``ws-default``
workspace. Bot ``owner`` memberships become ``admin`` (Bot Admin): the
bot-level owner role is retired, Workspace Admins now hold that power.
Every admin with a bot membership gets a ``member`` row in Default.

Deliberate: former owners are NOT made Workspace Admins of Default. That
would hand them every other bot in Default too. They keep editing their
own bots but lose invite, member management, delete/restore and bot
creation until the superadmin promotes them (Workspaces → Members). Each
downgraded account is logged (ids only) so operators can follow up.

Shares the 016 prefix with ``016_helpdesk_session_tickets``; that is
fine (peewee_migrate orders by full name and the two touch different
tables). It can't be renamed: peewee_migrate re-reads every applied
migration file, so databases that already ran ``016_workspaces`` would
fail to start.

Raw SQL throughout, like 008, so SQLite and Postgres behave the same.
"""
import logging

import peewee as pw
from peewee_migrate import Migrator

DEFAULT_WORKSPACE_ID = "ws-default"

log = logging.getLogger(__name__)


def _log_owner_downgrades(database: pw.Database) -> None:
    try:
        rows = database.execute_sql(
            "SELECT m.admin_id, COUNT(*) FROM admin_bot_membership m "
            "JOIN admin_user a ON a.id = m.admin_id "
            "WHERE m.role = 'owner' AND a.is_superadmin = %s GROUP BY m.admin_id" % database.param,
            (False,),
        ).fetchall()
    except Exception:
        log.exception("[016_workspaces] could not list bot owners before the upgrade")
        return
    for admin_id, bots in rows:
        log.warning(
            "[016_workspaces] admin %s owned %d bot(s); now Bot Admin of them in the Default "
            "workspace. Promote to Workspace Admin from Workspaces > Members if they should "
            "keep inviting, managing members, deleting or creating bots.", admin_id, bots,
        )
    if rows:
        log.warning("[016_workspaces] %d former bot owner(s) downgraded to Bot Admin", len(rows))


def migrate(migrator: Migrator, database: pw.Database, *, fake=False):
    if not fake:
        _log_owner_downgrades(database)
    migrator.sql(
        'CREATE TABLE IF NOT EXISTS "workspace" ('
        '"id" VARCHAR(64) NOT NULL PRIMARY KEY, '
        '"slug" VARCHAR(64) NOT NULL, '
        '"name" VARCHAR(255) NOT NULL, '
        '"created_by" VARCHAR(64), '
        '"created_at" TIMESTAMP NOT NULL, '
        '"updated_at" TIMESTAMP NOT NULL, '
        '"deleted_at" TIMESTAMP)'
    )
    migrator.sql('CREATE UNIQUE INDEX IF NOT EXISTS "workspace_slug" ON "workspace" ("slug")')

    migrator.sql(
        'CREATE TABLE IF NOT EXISTS "workspace_membership" ('
        '"id" VARCHAR(64) NOT NULL PRIMARY KEY, '
        '"admin_id" VARCHAR(255) NOT NULL REFERENCES "admin_user" ("id") ON DELETE CASCADE, '
        '"workspace_id" VARCHAR(64) NOT NULL REFERENCES "workspace" ("id") ON DELETE CASCADE, '
        '"role" VARCHAR(32) NOT NULL, '
        '"created_by" VARCHAR(64), '
        '"created_at" TIMESTAMP NOT NULL, '
        '"updated_at" TIMESTAMP NOT NULL)'
    )
    migrator.sql(
        'CREATE UNIQUE INDEX IF NOT EXISTS "workspace_membership_admin_workspace" '
        'ON "workspace_membership" ("admin_id", "workspace_id")'
    )
    migrator.sql(
        'CREATE INDEX IF NOT EXISTS "workspace_membership_workspace" '
        'ON "workspace_membership" ("workspace_id")'
    )

    migrator.sql("ALTER TABLE bots ADD COLUMN workspace_id VARCHAR(64)")
    migrator.sql('CREATE INDEX IF NOT EXISTS "bots_workspace_id" ON "bots" ("workspace_id")')
    migrator.sql("ALTER TABLE workspace_bot_templates ADD COLUMN workspace_id VARCHAR(64)")
    migrator.sql(
        'CREATE INDEX IF NOT EXISTS "workspace_bot_templates_workspace_id" '
        'ON "workspace_bot_templates" ("workspace_id")'
    )
    migrator.sql("ALTER TABLE pending_admin ADD COLUMN target_workspace_id VARCHAR(64)")
    migrator.sql("ALTER TABLE pending_admin ADD COLUMN workspace_role VARCHAR(32)")

    # ---- backfill ----
    migrator.sql(
        "INSERT INTO workspace (id, slug, name, created_by, created_at, updated_at) "
        f"VALUES ('{DEFAULT_WORKSPACE_ID}', 'default', 'Default', NULL, "
        "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
    )
    migrator.sql(f"UPDATE bots SET workspace_id = '{DEFAULT_WORKSPACE_ID}' WHERE workspace_id IS NULL")
    migrator.sql(
        f"UPDATE workspace_bot_templates SET workspace_id = '{DEFAULT_WORKSPACE_ID}' "
        "WHERE workspace_id IS NULL"
    )
    migrator.sql("UPDATE admin_bot_membership SET role = 'admin' WHERE role = 'owner'")
    migrator.sql(
        "INSERT INTO workspace_membership "
        "(id, admin_id, workspace_id, role, created_by, created_at, updated_at) "
        f"SELECT 'wsm-' || m.admin_id, m.admin_id, '{DEFAULT_WORKSPACE_ID}', 'member', NULL, "
        "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP "
        "FROM (SELECT DISTINCT admin_id FROM admin_bot_membership) m"
    )
    # Pending bot invites keep working; give them a workspace and drop the
    # retired owner role from their grants.
    migrator.sql(
        f"UPDATE pending_admin SET target_workspace_id = '{DEFAULT_WORKSPACE_ID}' "
        "WHERE target_bot_id IS NOT NULL AND target_workspace_id IS NULL"
    )
    migrator.sql(
        "UPDATE pending_admin SET bot_assignments = "
        "REPLACE(bot_assignments, '\"role\": \"owner\"', '\"role\": \"admin\"') "
        "WHERE bot_assignments IS NOT NULL"
    )


def rollback(migrator: Migrator, database: pw.Database, *, fake=False):
    # Raw DROP COLUMN: the columns were added with raw SQL, so
    # ``remove_fields`` doesn't know them (SQLite needs >= 3.35).
    # Bot ``owner`` rows are not restored; they stay ``admin``.
    migrator.sql("ALTER TABLE pending_admin DROP COLUMN workspace_role")
    migrator.sql("ALTER TABLE pending_admin DROP COLUMN target_workspace_id")
    migrator.sql('DROP INDEX IF EXISTS "workspace_bot_templates_workspace_id"')
    migrator.sql("ALTER TABLE workspace_bot_templates DROP COLUMN workspace_id")
    migrator.sql('DROP INDEX IF EXISTS "bots_workspace_id"')
    migrator.sql("ALTER TABLE bots DROP COLUMN workspace_id")
    migrator.sql('DROP TABLE IF EXISTS "workspace_membership"')
    migrator.sql('DROP TABLE IF EXISTS "workspace"')
