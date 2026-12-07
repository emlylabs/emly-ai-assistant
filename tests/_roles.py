"""Test helper: give an admin a role on a bot.

``owner`` is no longer a bot-level role (016_workspaces): owner-level
power belongs to Workspace Admins, so ``owner`` here makes the admin a
Workspace Admin of the bot's workspace. Other roles are bot grants.
"""
from __future__ import annotations

import uuid


def grant_role(admin_id: str, bot_id: str, role: str) -> None:
    from models.admin_bot_memberships import AdminBotMemberships
    from models.bots import Bots
    from models.workspaces import WS_ROLE_ADMIN, WS_ROLE_MEMBER, Workspaces

    bot = Bots.get_by_id(bot_id)
    if role == "owner":
        Workspaces.add_member(admin_id, bot.workspace_id, WS_ROLE_ADMIN)
        return
    Workspaces.add_member(admin_id, bot.workspace_id, WS_ROLE_MEMBER)
    AdminBotMemberships.grant(f"mbr-{uuid.uuid4()}", admin_id, bot_id, role)
