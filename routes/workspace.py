"""Workspace-scoped admin routes.

§6 of ``improve-ux.md``: cross-bot operations. This module exposes:

- ``GET/PUT /api/admin/workspace/settings`` — workspace defaults
  (theme tokens, default LLM, default limits). Read open to any
  authenticated admin; write requires superadmin.
- ``GET/POST/DELETE /api/admin/workspace/templates`` — admin-saved
  bot templates that the create wizard lists alongside the code-baked
  starter templates.
- ``POST /api/admin/bots/bulk-action`` — apply pause/unpause/delete/tag
  to a slug list in one round-trip. Each row is processed independently
  so a single 403 doesn't abort the batch.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from models.admin_users import AdminUserModel
from models.bots import Bots
from models.workspace_bot_templates import WorkspaceBotTemplates
from models.workspace_settings import WorkspaceSettingsStore
from services.audit import audit, audited_change
from services.auth.dependencies import get_admin
from models.workspaces import DEFAULT_WORKSPACE_ID, Workspaces
from services.authz import (
    can_create_bots,
    is_workspace_admin,
    require_bot_creator,
    require_owner,
    require_superadmin,
    require_writer,
    visible_bot_ids,
)
from services.config_gate import check_new_config

log = logging.getLogger(__name__)
router = APIRouter()


# ---------------------------------------------------------------------------
# Workspace settings
# ---------------------------------------------------------------------------


_WORKSPACE_SETTINGS_MAX_BYTES = 64 * 1024  # 64 KB serialized cap
_WORKSPACE_SETTINGS_MAX_KEYS = 256
_WORKSPACE_SETTINGS_KEY_RE = __import__("re").compile(r"^[a-zA-Z0-9_.\-]{1,64}$")


def _validate_workspace_settings(settings: Dict[str, Any]) -> None:
    """Defense-in-depth checks before persisting the blob.

    Stops a malformed PUT from poisoning shared workspace state (which
    every editor reads as "ghost text" defaults). Doesn't enforce a
    typed shape — we still let the UI evolve its key set — but it does
    cap size, key count, key shape, and per-value primitive depth so
    one bad write can't break every other admin's editor.
    """
    import json

    if not isinstance(settings, dict):
        raise HTTPException(status_code=400, detail={"code": "invalid_settings"})
    if len(settings) > _WORKSPACE_SETTINGS_MAX_KEYS:
        raise HTTPException(
            status_code=400,
            detail={"code": "too_many_keys", "limit": _WORKSPACE_SETTINGS_MAX_KEYS},
        )
    for key in settings.keys():
        if not isinstance(key, str) or not _WORKSPACE_SETTINGS_KEY_RE.match(key):
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_key", "key": str(key)[:64]},
            )
    from services.otp import (
        MAX_EXPIRES_IN_MINUTES,
        MIN_EXPIRES_IN_MINUTES,
        WORKSPACE_EXPIRY_KEY,
        valid_expiry_minutes,
    )

    otp_expiry = settings.get(WORKSPACE_EXPIRY_KEY)
    if otp_expiry is not None and not valid_expiry_minutes(otp_expiry):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_value",
                "key": WORKSPACE_EXPIRY_KEY,
                "message": (
                    f"Must be a whole number of minutes from {MIN_EXPIRES_IN_MINUTES} "
                    f"to {MAX_EXPIRES_IN_MINUTES}."
                ),
            },
        )
    from services.model_prices import SETTINGS_KEY as PRICES_KEY, InvalidModelPrices, validate as validate_prices

    if PRICES_KEY in settings:
        try:
            validate_prices(settings[PRICES_KEY])
        except InvalidModelPrices as exc:
            raise HTTPException(status_code=400,
                                detail={"code": "invalid_value", "key": PRICES_KEY, "message": str(exc)})
    try:
        encoded = json.dumps(settings, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "non_serializable", "message": str(exc)},
        )
    if len(encoded.encode("utf-8")) > _WORKSPACE_SETTINGS_MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail={"code": "settings_too_large", "limit_bytes": _WORKSPACE_SETTINGS_MAX_BYTES},
        )


class WorkspaceSettingsPayload(BaseModel):
    """Free-form key-value blob. The schema is intentionally loose: the UI
    decides what keys mean; the backend just persists. As patterns emerge
    we can graduate well-known keys to typed fields. The settings dict is
    further validated in the route handler against size / key-shape caps."""

    settings: Dict[str, Any] = Field(default_factory=dict)


class WorkspaceSettingsResponse(BaseModel):
    settings: Dict[str, Any]
    updated_at: str
    updated_by_admin_id: Optional[str] = None


@router.get("/workspace/settings", response_model=WorkspaceSettingsResponse)
def get_workspace_settings(_admin: AdminUserModel = Depends(get_admin)):
    """Any admin can read workspace defaults. Surfacing inline in the
    per-bot editor as "Using workspace default" needs every editor session
    to have read access."""
    s = WorkspaceSettingsStore.get()
    return WorkspaceSettingsResponse(
        settings=s.settings,
        updated_at=s.updated_at.isoformat(),
        updated_by_admin_id=s.updated_by_admin_id,
    )


@router.put("/workspace/settings", response_model=WorkspaceSettingsResponse)
@audited_change
def put_workspace_settings(
    payload: WorkspaceSettingsPayload,
    admin: AdminUserModel = Depends(get_admin),
):
    """Replace workspace defaults wholesale. Superadmin-only — these
    settings affect every new bot and every editor's "ghost text"
    indicator. Audit trail lives in ``updated_by_admin_id``."""
    require_superadmin(admin)
    _validate_workspace_settings(payload.settings)
    s = WorkspaceSettingsStore.put(payload.settings, admin_id=admin.id)
    log.info("workspace.settings.updated by=%s keys=%s", admin.id, sorted(payload.settings.keys()))
    audit(
        "workspace.settings_updated",
        admin_id=admin.id,
        target_type="workspace",
        payload={"keys": sorted(payload.settings.keys())},
    )
    return WorkspaceSettingsResponse(
        settings=s.settings,
        updated_at=s.updated_at.isoformat(),
        updated_by_admin_id=s.updated_by_admin_id,
    )


# ---------------------------------------------------------------------------
# Workspace bot templates
# ---------------------------------------------------------------------------


class WorkspaceTemplateResponse(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    created_by_admin_id: Optional[str] = None
    # null = global template (superadmin-managed), usable in every workspace
    workspace_id: Optional[str] = None
    created_at: str
    updated_at: str


class WorkspaceTemplateDetail(WorkspaceTemplateResponse):
    config_json: Dict[str, Any]


class CreateWorkspaceTemplateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=512)
    # Caller can either snapshot from an existing bot they're a member of,
    # or pass the config blob directly (used by the "save as workspace
    # template" button inside the config editor).
    source_bot_slug: Optional[str] = None
    config_json: Optional[Dict[str, Any]] = None
    # Workspace id or slug. Omitted → the source bot's workspace, else Default.
    # ``global=true`` (superadmin only) makes it usable in every workspace.
    workspace_id: Optional[str] = None
    is_global: bool = Field(default=False, alias="global")


def _can_use_template(admin: AdminUserModel, workspace_id: Optional[str]) -> bool:
    """Templates are full bot configs (S14): readable by whoever may
    create bots where the template applies."""
    if workspace_id is None:
        return can_create_bots(admin)
    return can_create_bots(admin, workspace_id)


@router.get("/workspace/templates", response_model=List[WorkspaceTemplateResponse])
def list_workspace_templates(admin: AdminUserModel = Depends(get_admin), workspace_id: Optional[str] = None):
    """Templates for one workspace (its own + global), or every template
    the admin can use when ``workspace_id`` is omitted."""
    if workspace_id:
        ws = Workspaces.resolve(workspace_id)
        if ws is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "workspace_not_found"})
        rows = WorkspaceBotTemplates.list_for_workspace(ws.id)
    else:
        rows = WorkspaceBotTemplates.list()
    rows = [r for r in rows if _can_use_template(admin, r.workspace_id)]
    return [
        WorkspaceTemplateResponse(
            id=r.id,
            name=r.name,
            description=r.description,
            created_by_admin_id=r.created_by_admin_id,
            workspace_id=r.workspace_id,
            created_at=r.created_at.isoformat(),
            updated_at=r.updated_at.isoformat(),
        )
        for r in rows
    ]


# S14: a template is a full bot config (prompts, forms, alert recipients,
# allowed origins), often snapshotted from a real bot. Only people who can
# create bots from templates may read or add them.
MAX_WORKSPACE_TEMPLATES = 200
MAX_TEMPLATE_CONFIG_BYTES = 256 * 1024


@router.get("/workspace/templates/{template_id}", response_model=WorkspaceTemplateDetail)
def get_workspace_template(template_id: str, admin: AdminUserModel = Depends(get_admin)):
    row = WorkspaceBotTemplates.get_by_id(template_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Template not found")
    require_bot_creator(admin, row.workspace_id)
    return WorkspaceTemplateDetail(
        id=row.id,
        name=row.name,
        description=row.description,
        config_json=row.config_json,
        created_by_admin_id=row.created_by_admin_id,
        workspace_id=row.workspace_id,
        created_at=row.created_at.isoformat(),
        updated_at=row.updated_at.isoformat(),
    )


@router.post(
    "/workspace/templates",
    response_model=WorkspaceTemplateDetail,
    status_code=status.HTTP_201_CREATED,
)
@audited_change
def create_workspace_template(
    payload: CreateWorkspaceTemplateRequest,
    admin: AdminUserModel = Depends(get_admin),
):
    """Either snapshot from a source bot (caller must be a writer on it) or
    accept an explicit ``config_json``. Both paths land in the same
    table; the source bot is just a convenience. Only bot creators may
    add templates (S14), in the workspaces where they may."""
    source_bot = None
    if payload.source_bot_slug:
        source_bot = Bots.get_by_slug(payload.source_bot_slug)
        if source_bot is None or source_bot.is_deleted:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source bot not found")
    target_ws_id: Optional[str]
    if payload.is_global:
        require_superadmin(admin)
        target_ws_id = None
    else:
        ref = payload.workspace_id or (source_bot.workspace_id if source_bot else None) or DEFAULT_WORKSPACE_ID
        ws = Workspaces.resolve(ref)
        if ws is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "workspace_not_found"})
        target_ws_id = ws.id
        require_bot_creator(admin, target_ws_id)
    # Per workspace (global templates have their own allowance), so one
    # workspace can't use up everyone's.
    if WorkspaceBotTemplates.count_in(target_ws_id) >= MAX_WORKSPACE_TEMPLATES:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail={"code": "template_limit", "limit": MAX_WORKSPACE_TEMPLATES})
    config = payload.config_json
    copied_from = None
    if source_bot is not None:
        bot = source_bot
        require_writer(admin, bot.id)
        # Snapshot the source's config, minus the legacy ``agent_config``
        # block: ``BotConfig`` forbids it, so a bot created from a template
        # carrying it couldn't load.
        copied_from = bot.config_json or {}
        config = dict(copied_from)
        config.pop("agent_config", None)
    if not isinstance(config, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Either source_bot_slug or config_json is required",
        )
    if len(json.dumps(config, default=str)) > MAX_TEMPLATE_CONFIG_BYTES:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                            detail={"code": "template_too_large", "max_bytes": MAX_TEMPLATE_CONFIG_BYTES})
    # Bots created from this template store it as-is, so it must pass the
    # same checks as a config save (G1d/N4).
    check_new_config(config, copied_from=copied_from)
    template_id = f"wt-{uuid.uuid4()}"
    row = WorkspaceBotTemplates.insert(
        id=template_id,
        name=payload.name,
        description=payload.description,
        config_json=config,
        created_by_admin_id=admin.id,
        workspace_id=target_ws_id,
    )
    log.info("workspace.template.created by=%s template=%s name=%r", admin.id, template_id, payload.name)
    audit(
        "workspace.template_created",
        admin_id=admin.id,
        target_type="workspace_template",
        target_id=template_id,
        payload={"name": payload.name, "source_bot_slug": payload.source_bot_slug,
                 "workspace_id": target_ws_id},
    )
    return WorkspaceTemplateDetail(
        id=row.id,
        name=row.name,
        description=row.description,
        config_json=row.config_json,
        created_by_admin_id=row.created_by_admin_id,
        workspace_id=row.workspace_id,
        created_at=row.created_at.isoformat(),
        updated_at=row.updated_at.isoformat(),
    )


@router.delete("/workspace/templates/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
@audited_change
def delete_workspace_template(
    template_id: str,
    admin: AdminUserModel = Depends(get_admin),
):
    row = WorkspaceBotTemplates.get_by_id(template_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Template not found")
    # Global templates: superadmin. Workspace templates: its Workspace Admins.
    if row.workspace_id is None:
        require_superadmin(admin)
    elif not is_workspace_admin(admin, row.workspace_id):
        require_superadmin(admin)  # raises the audited 403
    if not WorkspaceBotTemplates.delete(template_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Template not found")
    log.info("workspace.template.deleted by=%s template=%s", admin.id, template_id)
    audit(
        "workspace.template_deleted",
        admin_id=admin.id,
        target_type="workspace_template",
        target_id=template_id,
    )


# ---------------------------------------------------------------------------
# Bulk actions on bots.
#
# The /bots table's row-selection feature commits via this endpoint. Each
# slug is processed independently so a single 403 / 409 doesn't abort the
# whole batch — the response surfaces per-row status so the UI can show
# partial success.
# ---------------------------------------------------------------------------


BulkActionName = Literal["pause", "unpause", "delete", "tag-add", "tag-remove"]


class BulkBotActionRequest(BaseModel):
    action: BulkActionName
    slugs: List[str] = Field(min_length=1, max_length=200)
    # Used by tag-add / tag-remove only.
    tag: Optional[str] = None


class BulkBotActionResult(BaseModel):
    slug: str
    status: str  # "ok" | "skipped" | "error"
    detail: Optional[str] = None
    code: Optional[str] = None  # structured error code for "error" rows


class BulkBotActionResponse(BaseModel):
    results: List[BulkBotActionResult]


@router.post("/bots/bulk-action", response_model=BulkBotActionResponse)
@audited_change
def bulk_bot_action(
    payload: BulkBotActionRequest,
    admin: AdminUserModel = Depends(get_admin),
):
    """Apply ``action`` to every slug. Per-bot authz is re-checked
    (writer for pause/unpause/tag; owner for delete) so an admin
    selecting bots they don't own gets per-row errors rather than the
    batch silently mutating things they aren't allowed to touch."""
    if payload.action in ("tag-add", "tag-remove") and not (payload.tag or "").strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="tag is required for tag actions")
    results: List[BulkBotActionResult] = []
    for slug in payload.slugs:
        bot = Bots.get_by_slug(slug)
        if bot is None or bot.is_deleted:
            results.append(BulkBotActionResult(slug=slug, status="error", detail="not_found"))
            continue
        try:
            if payload.action == "delete":
                require_owner(admin, bot.id)
                Bots.soft_delete(bot.id)
                results.append(BulkBotActionResult(slug=slug, status="ok"))
                try:
                    from utils.dependencies import AGENT_SERVICE_INSTANCE
                    AGENT_SERVICE_INSTANCE.invalidate_bot(bot.id)
                except Exception:
                    log.exception("invalidate_bot after bulk delete bot=%s", bot.id)
                continue
            require_writer(admin, bot.id)
            if payload.action == "pause":
                if not bot.is_active:
                    results.append(BulkBotActionResult(slug=slug, status="skipped", detail="already_paused"))
                    continue
                Bots.set_active(bot.id, False)
                results.append(BulkBotActionResult(slug=slug, status="ok"))
            elif payload.action == "unpause":
                if bot.is_active:
                    results.append(BulkBotActionResult(slug=slug, status="skipped", detail="already_live"))
                    continue
                Bots.set_active(bot.id, True)
                results.append(BulkBotActionResult(slug=slug, status="ok"))
            elif payload.action in ("tag-add", "tag-remove"):
                current = list(bot.tags or [])
                changed = False
                if payload.action == "tag-add" and payload.tag not in current:
                    current.append(payload.tag)
                    changed = True
                elif payload.action == "tag-remove" and payload.tag in current:
                    current = [t for t in current if t != payload.tag]
                    changed = True
                if changed:
                    Bots.update_tags(bot.id, current)
                    results.append(BulkBotActionResult(slug=slug, status="ok"))
                else:
                    results.append(BulkBotActionResult(slug=slug, status="skipped", detail="no_change"))
        except HTTPException as exc:
            # ``exc.detail`` is typically the structured ``{"code": ...}``
            # dict that ``services.authz`` raises. Preserve the code field
            # so the UI can render structured errors instead of parsing a
            # Python-repr blob.
            detail = exc.detail
            code: Optional[str] = None
            if isinstance(detail, dict):
                code = detail.get("code")
                detail_str = code or str(detail)
            else:
                detail_str = str(detail)
            results.append(
                BulkBotActionResult(
                    slug=slug,
                    status="error",
                    detail=detail_str[:120],
                    code=code,
                )
            )
        except Exception as exc:
            log.exception("bulk bot action failed slug=%s", slug)
            results.append(
                BulkBotActionResult(
                    slug=slug,
                    status="error",
                    detail=str(exc)[:120],
                    code="internal_error",
                )
            )
    log.info(
        "bots.bulk_action by=%s action=%s slugs=%d tag=%s",
        admin.id,
        payload.action,
        len(payload.slugs),
        payload.tag,
    )
    audit(
        "bots.bulk_action",
        admin_id=admin.id,
        target_type="bot",
        payload={
            "action": payload.action,
            "tag": payload.tag,
            "results": [
                {"slug": r.slug, "status": r.status, "detail": r.detail}
                for r in results
            ],
        },
    )
    return BulkBotActionResponse(results=results)


# ---------------------------------------------------------------------------
# Workspace-wide crawl monitor (§11 T7)
# ---------------------------------------------------------------------------


class WorkspaceCrawlJobRow(BaseModel):
    """One row in the workspace-wide crawl listing. Adds ``bot_slug`` +
    ``bot_name`` so the UI can render the bot without an N+1 lookup."""

    id: str
    bot_id: str
    bot_slug: str
    bot_name: str
    seed_url: str
    status: str
    pages_total: int
    pages_done: int
    pages_skipped: int
    pages_failed: int
    document_type: str
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    completed_at: Optional[str] = None


class WorkspaceCrawlJobsResponse(BaseModel):
    items: List[WorkspaceCrawlJobRow]
    total: int
    limit: int
    offset: int


@router.get("/crawl-jobs", response_model=WorkspaceCrawlJobsResponse)
def list_workspace_crawl_jobs(
    limit: int = 50,
    offset: int = 0,
    workspace_id: Optional[str] = None,
    admin: AdminUserModel = Depends(get_admin),
):
    """Every recent crawl across every bot the caller can read.

    Superadmins see all active bots; everyone else is scoped to their
    membership list. The endpoint is read-only — pause/resume/cancel
    still happen per-bot to keep the existing audit-trail and authz
    paths intact.
    """
    from models.crawl_jobs import Crawl_Jobs

    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))

    ws_id = None
    if workspace_id:
        ws = Workspaces.resolve(workspace_id)
        if ws is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"code": "workspace_not_found"})
        ws_id = ws.id
    bots = [
        b
        for b in (Bots.get_by_id(bid) for bid in sorted(visible_bot_ids(admin, ws_id)))
        if b is not None and not b.is_deleted
    ]
    bot_ids = [b.id for b in bots]
    by_id = {b.id: b for b in bots}

    jobs = Crawl_Jobs.list_for_bots(bot_ids, limit=limit, offset=offset)
    total = Crawl_Jobs.count_for_bots(bot_ids)
    items = [
        WorkspaceCrawlJobRow(
            id=j["id"],
            bot_id=j["bot_id"],
            bot_slug=by_id[j["bot_id"]].slug if j["bot_id"] in by_id else "",
            bot_name=by_id[j["bot_id"]].name if j["bot_id"] in by_id else "",
            seed_url=j["seed_url"],
            status=j["status"],
            pages_total=j["pages_total"],
            pages_done=j["pages_done"],
            pages_skipped=j["pages_skipped"],
            pages_failed=j["pages_failed"],
            document_type=j["document_type"],
            created_at=j.get("created_at"),
            updated_at=j.get("updated_at"),
            completed_at=j.get("completed_at"),
        )
        for j in jobs
        if j["bot_id"] in by_id
    ]
    return WorkspaceCrawlJobsResponse(items=items, total=total, limit=limit, offset=offset)
