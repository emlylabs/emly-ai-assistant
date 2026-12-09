"""016_workspaces upgrades an existing database without losing access.

Everything moves into the Default workspace; bot ``owner`` rows become
``admin`` (Bot Admin); every admin with a bot grant becomes a ``member``
of Default; pending bot invites keep working.
"""
from __future__ import annotations

from pathlib import Path

import peewee as pw
from peewee_migrate import Router

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


def test_upgrade_moves_everything_into_default(tmp_path, caplog):
    db = pw.SqliteDatabase(str(tmp_path / "up.db"))
    Router(db, migrate_dir=MIGRATIONS).run("014_crm_connections")

    now = "2026-01-01 00:00:00"
    db.execute_sql(
        "INSERT INTO admin_user (id, email, password_hash, is_active, email_verified, is_superadmin, "
        "created_at, updated_at) VALUES "
        f"('adm-1', 'one@x.example', '', 1, 1, 0, '{now}', '{now}'), "
        f"('adm-2', 'two@x.example', '', 1, 1, 0, '{now}', '{now}')"
    )
    db.execute_sql(
        "INSERT INTO bots (id, slug, name, is_active, is_deleted, config_schema_version, config_version, "
        "current_owner_count, widget_key_version, created_at, updated_at) VALUES "
        f"('bot-1', 'one', 'One', 1, 0, 1, 0, 0, 1, '{now}', '{now}')"
    )
    db.execute_sql(
        "INSERT INTO admin_bot_membership (id, admin_id, bot_id, role, created_at, updated_at) VALUES "
        f"('m1', 'adm-1', 'bot-1', 'owner', '{now}', '{now}'), "
        f"('m2', 'adm-2', 'bot-1', 'viewer', '{now}', '{now}')"
    )
    db.execute_sql(
        "INSERT INTO workspace_bot_templates (id, name, config_json, created_at, updated_at) "
        f"VALUES ('wt-1', 'T', '{{}}', '{now}', '{now}')"
    )
    db.execute_sql(
        "INSERT INTO pending_admin (id, email, is_superadmin, bot_assignments, created_at, token, status, "
        "kind, target_bot_id) VALUES ('p1', 'new@x.example', 0, "
        "'[{\"bot_id\": \"bot-1\", \"role\": \"owner\"}]', "
        f"'{now}', 'tok', 'pending', 'space_invite', 'bot-1')"
    )

    router = Router(db, migrate_dir=MIGRATIONS)
    with caplog.at_level("WARNING"):
        router.run()
    assert router.diff == []
    # Former owners are told about, by id only (no emails in logs).
    downgrades = [r.getMessage() for r in caplog.records if "016_workspaces" in r.getMessage()]
    assert any("adm-1" in m and "Bot Admin" in m for m in downgrades)
    assert not any("adm-2" in m for m in downgrades)  # was a viewer, not an owner
    assert not any("@x.example" in m for m in downgrades)
    # 017: the emailed-code table exists.
    assert db.execute_sql("SELECT COUNT(*) FROM admin_email_code").fetchone() == (0,)

    def one(sql):
        return db.execute_sql(sql).fetchall()

    assert one("SELECT id, slug FROM workspace") == [("ws-default", "default")]
    assert one("SELECT workspace_id FROM bots") == [("ws-default",)]
    assert one("SELECT workspace_id FROM workspace_bot_templates") == [("ws-default",)]
    assert sorted(one("SELECT admin_id, role FROM admin_bot_membership")) == [
        ("adm-1", "admin"), ("adm-2", "viewer")]
    assert sorted(one("SELECT admin_id, workspace_id, role FROM workspace_membership")) == [
        ("adm-1", "ws-default", "member"), ("adm-2", "ws-default", "member")]
    (row,) = one("SELECT target_workspace_id, bot_assignments FROM pending_admin")
    assert row[0] == "ws-default" and '"role": "admin"' in row[1]
