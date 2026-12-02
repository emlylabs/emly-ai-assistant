"""Server-side bot config validator.

Authoritative implementation of the rules surfaced in
``ui/lib/config-validation.ts``. The TypeScript module remains as a
client-side preview so the editor can show issues on every keystroke
without a round-trip; this module is what save / publish gates trust.

Rule families:
    R*  — config-internal rules (mirror the TS validator one-for-one).
    RT* — runtime-correctness rules. They look at state the client
          can't see (decrypted API key presence, deployment fallback
          envs, etc.) so they only run server-side.

Severity contract (consumed by ``routes/admin_bot_dashboard.py``):
    error    — blocks publish; blocks save when the workspace toggle is on
    warning  — surfaces in the workspace overview + picker tooltips
    info     — dismissible advisory only

The rule keys (``R1_empty_prompt_<topic>``, ``RT1_missing_api_key`` …)
must stay stable — UIs may dedupe / dismiss by key.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urlparse

log = logging.getLogger(__name__)


IssueSeverity = Literal["error", "warning", "info"]

# Tabs in the per-bot config editor. Mirrors the TS ``Issue.section`` union
# so the UI can route a click on an issue to the right tab.
IssueSection = Literal[
    "identity",
    "widget",
    "topics",
    "forms",
    "llm",
    "rag",
    "limits",
    "raw",
    "knowledge",
]


@dataclass
class Issue:
    """One validation finding. Serialized as JSON by the FastAPI layer."""

    severity: IssueSeverity
    key: str
    section: IssueSection
    message: str
    cta: Optional[Dict[str, str]] = None
    # Dotted config path the issue is about, for rules that check a single
    # value (R16–R23). Lets the save routes tell a value the admin just
    # entered from one already stored. Not serialized.
    field: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "severity": self.severity,
            "key": self.key,
            "section": self.section,
            "message": self.message,
        }
        if self.cta is not None:
            out["cta"] = self.cta
        return out


@dataclass
class ValidationContext:
    """Inputs the validator needs beyond the raw config blob.

    The validate-without-save endpoint fills as many of these as it can
    cheaply; the publish/save gates fill all of them because they're
    operating on a known bot.
    """

    bot_id: Optional[str] = None
    bot_slug: Optional[str] = None
    file_count: Optional[int] = None
    # Runtime probes (None = "didn't probe"; the rules skip rather than
    # firing a false positive when a probe is unavailable).
    has_bot_api_key: Optional[bool] = None
    has_deployment_api_key: Optional[bool] = None
    has_deployment_model: Optional[bool] = None
    has_deployment_endpoint: Optional[bool] = None
    known_model_names: Optional[set[str]] = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _as_obj(v: Any) -> Dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _as_str(v: Any) -> str:
    return v if isinstance(v, str) else ""


_DECIMAL_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


def _as_num(v: Any) -> Optional[float]:
    """Numeric value of ``v``, or None. Numeric strings ("0.7") count, as
    the config schema coerces them, so rules judge the value that's saved."""
    if isinstance(v, str):
        if not _DECIMAL_RE.match(v.strip()):
            return None
        v = float(v.strip())
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if v != v or v == float("inf") or v == float("-inf"):  # NaN / inf guard
            return None
        return float(v)
    return None


def _str_array(v: Any) -> List[str]:
    if not isinstance(v, list):
        return []
    return [x for x in v if isinstance(x, str)]


# ---------------------------------------------------------------------------
# c_forms_selected walker
# ---------------------------------------------------------------------------
# We don't need full ``actionFromForm`` parity here — the validator only
# reads ``name``, kind-flags, ``trigger_code``, ``belongs_to``, ``alert_emails``,
# and the form-fields count. Keeping this minimal avoids duplicating the
# whole TS adapter.
@dataclass
class _ActionView:
    name: str
    kind: str  # "show_form" | "send_alert" | "open_link" | "advanced"
    trigger_kind: str  # "bot_decides" | "start_chat" | "starter_message" | "bot_button_link" | "bot_button_card"
    trigger_code: Optional[str]
    belongs_to: List[str]
    form_preset: Optional[str]  # "auth_form" | "custom" | None
    form_field_count: int
    has_alert: bool
    alert_recipients: List[str]


def _has_form_fields(form_schema: Dict[str, Any]) -> bool:
    form = form_schema.get("form")
    if not isinstance(form, dict):
        return False
    return any(k != "submit" for k in form.keys())


def _form_field_count(form_schema: Dict[str, Any]) -> int:
    form = form_schema.get("form")
    if not isinstance(form, dict):
        return 0
    return sum(1 for k in form.keys() if k != "submit")


def _has_alert(trigger: Dict[str, Any]) -> bool:
    if bool(trigger.get("email_alert")):
        return True
    emails = trigger.get("alert_emails")
    if isinstance(emails, str) and emails.strip():
        return True
    if isinstance(emails, list) and any(isinstance(e, str) and e.strip() for e in emails):
        return True
    return False


def _has_link(trigger: Dict[str, Any]) -> bool:
    if bool(trigger.get("utm_tracking")):
        return True
    q = trigger.get("utm_tracking_query")
    if isinstance(q, dict):
        ct_url = q.get("ct_url")
        return isinstance(ct_url, str) and bool(ct_url)
    return False


def _infer_kind(form_schema: Dict[str, Any], trigger: Dict[str, Any]) -> str:
    flags = [
        _has_form_fields(form_schema),
        _has_alert(trigger),
        _has_link(trigger),
    ]
    set_count = sum(1 for f in flags if f)
    if set_count > 1:
        return "advanced"
    if flags[1]:
        return "send_alert"
    if flags[2]:
        return "open_link"
    return "show_form"


def _parse_trigger_kind(value: Any) -> str:
    if not isinstance(value, str):
        return "bot_decides"
    mapping = {
        "START_CHAT": "start_chat",
        "STARTER_MESSAGES": "starter_message",
        "BUTTON_ON_LINK": "bot_button_link",
        "BUTTON_ON_CARD": "bot_button_card",
        "PROMPT": "bot_decides",
    }
    return mapping.get(value, "bot_decides")


def _walk_actions(c_forms_selected: Any) -> List[_ActionView]:
    out: List[_ActionView] = []
    if not isinstance(c_forms_selected, list):
        return out
    for entry in c_forms_selected:
        if not isinstance(entry, dict):
            continue
        for name, body in entry.items():
            if not isinstance(body, dict):
                continue
            form_schema = _as_obj(body.get("form_schema"))
            trigger = _as_obj(body.get("trigger"))
            kind = _infer_kind(form_schema, trigger)
            trigger_kind = _parse_trigger_kind(trigger.get("value"))
            # ``trigger_code`` only carries semantic weight when the trigger
            # is bot_decides — that's the path the router uses to fire an
            # action. Other trigger kinds don't dedupe on it.
            trigger_code: Optional[str] = None
            if trigger_kind == "bot_decides":
                raw_code = trigger.get("trigger_code")
                if isinstance(raw_code, str) and raw_code:
                    trigger_code = raw_code
            recipients: List[str] = []
            emails = trigger.get("alert_emails")
            if isinstance(emails, str):
                recipients = [e.strip() for e in emails.split(",") if e.strip()]
            elif isinstance(emails, list):
                recipients = [e.strip() for e in emails if isinstance(e, str) and e.strip()]
            form_preset: Optional[str] = None
            if _has_form_fields(form_schema) or form_schema.get("id") == "auth_form":
                form_preset = "auth_form" if form_schema.get("id") == "auth_form" else "custom"
            out.append(
                _ActionView(
                    name=str(name),
                    kind=kind,
                    trigger_kind=trigger_kind,
                    trigger_code=trigger_code,
                    belongs_to=_str_array(trigger.get("belongs_to")),
                    form_preset=form_preset,
                    form_field_count=_form_field_count(form_schema),
                    has_alert=_has_alert(trigger),
                    alert_recipients=recipients,
                )
            )
    return out


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def validate_config(config: Dict[str, Any], ctx: Optional[ValidationContext] = None) -> List[Issue]:
    """Run every rule against ``config``. Returns issues in stable order.

    ``ctx`` is optional so the validate-without-save endpoint can call us
    without resolving any DB state. Rules that need ``ctx`` skip when their
    required field is ``None``.
    """
    ctx = ctx or ValidationContext()
    issues: List[Issue] = []
    issues.extend(_run_config_rules(config, ctx))
    issues.extend(_run_runtime_rules(config, ctx))
    return issues


def group_issues(issues: List[Issue]) -> Dict[str, List[Issue]]:
    out: Dict[str, List[Issue]] = {"error": [], "warning": [], "info": []}
    for i in issues:
        out[i.severity].append(i)
    return out


def count_by_severity(issues: List[Issue]) -> Dict[str, int]:
    out = {"error": 0, "warning": 0, "info": 0}
    for i in issues:
        out[i.severity] += 1
    return out


# ---------------------------------------------------------------------------
# R* rules (config-internal — mirror ui/lib/config-validation.ts one-for-one)
# ---------------------------------------------------------------------------
def _run_config_rules(config: Dict[str, Any], ctx: ValidationContext) -> List[Issue]:
    issues: List[Issue] = []
    topics = _as_obj(config.get("topics"))
    topic_names = list(topics.keys())
    global_prompts = _as_obj(config.get("global_prompts"))
    limits = _as_obj(config.get("limits"))
    rag = _as_obj(config.get("rag"))

    # R13 — empty bot
    if not topic_names:
        issues.append(Issue(
            severity="info",
            key="R13_empty_bot",
            section="topics",
            message="This bot has no skills yet. Add at least one to enable chat.",
        ))

    seen_topic_names: set[str] = set()
    ticket_skills: List[str] = []
    for name in topic_names:
        t = _as_obj(topics.get(name))
        # Support-ticket skill: replies come from its settings, not a prompt.
        ticket = t.get("ticket") if isinstance(t.get("ticket"), dict) else None
        if ticket is not None:
            ticket_skills.append(name)
        requires_rag = bool(t.get("requires_rag"))
        skip_slot_filling = bool(t.get("skip_slot_filling"))
        slots = t.get("slots") if isinstance(t.get("slots"), list) else []
        prompts = _as_obj(t.get("prompts"))
        llm_response = _as_str(prompts.get("llm_response")).strip()

        # R1 — empty prompt
        if not llm_response and ticket is None:
            issues.append(Issue(
                severity="error",
                key=f"R1_empty_prompt_{name}",
                section="topics",
                message=f'Skill "{name}" has no response prompt. The bot will fall back to a generic reply.',
            ))

        # R2 — RAG enabled but no files
        if requires_rag and ctx.file_count == 0:
            cta: Optional[Dict[str, str]] = None
            if ctx.bot_slug:
                cta = {"label": "Upload files", "href": f"/bots/{ctx.bot_slug}/files"}
            issues.append(Issue(
                severity="error",
                key=f"R2_rag_no_files_{name}",
                section="topics",
                message=f'Skill "{name}" answers from your knowledge base, but no files are uploaded yet.',
                cta=cta,
            ))

        # R3 — collect info but 0 fields
        if not skip_slot_filling and not slots:
            issues.append(Issue(
                severity="warning",
                key=f"R3_no_fields_{name}",
                section="topics",
                message=f'Skill "{name}" is set to collect information but has no fields defined.',
            ))

        # R4 — collects fields but prompt missing {filled_slots}
        if slots and llm_response and "{filled_slots}" not in llm_response and ticket is None:
            issues.append(Issue(
                severity="warning",
                key=f"R4_no_filled_slots_{name}",
                section="topics",
                message=f'Skill "{name}" collects fields but its prompt doesn\'t reference {{filled_slots}} (will be appended automatically).',
            ))

        # R9 — required slot in skip_slot_filling skill
        if skip_slot_filling:
            required_slots = [s for s in slots if isinstance(s, dict) and s.get("required")]
            if required_slots:
                issues.append(Issue(
                    severity="warning",
                    key=f"R9_skip_slot_with_required_{name}",
                    section="topics",
                    message=f'Skill "{name}" has required fields but is set to skip information collection — those fields won\'t be asked.',
                ))

        # R10 — duplicate skill names (shouldn't happen via the UI; possible via Raw JSON)
        if name in seen_topic_names:
            issues.append(Issue(
                severity="error",
                key=f"R10_dup_skill_{name}",
                section="topics",
                message=f'Two skills share the name "{name}". The router will only see one.',
            ))
        seen_topic_names.add(name)

        if ticket is not None:
            providers = ticket.get("helpdesk_providers")
            # R14 — ticket skill with no helpdesk picked
            if not isinstance(providers, list) or not providers:
                issues.append(Issue(
                    severity="warning",
                    key=f"R14_ticket_no_helpdesk_{name}",
                    section="topics",
                    message=f'Skill "{name}" creates support tickets but no helpdesk is picked, so none will be created.',
                ))
            # R16 — fallback requester isn't an email
            fallback = _as_str(ticket.get("fallback_email")).strip()
            if fallback and not _EMAIL_RE.match(fallback):
                issues.append(Issue(
                    severity="error",
                    key=f"R16_ticket_bad_fallback_{name}",
                    section="topics",
                    message=f'Skill "{name}": the fallback email "{fallback}" isn\'t a valid email address.',
                ))

    # R15 — more than one support-ticket skill
    if len(ticket_skills) > 1:
        issues.append(Issue(
            severity="error",
            key="R15_multiple_ticket_skills",
            section="topics",
            message="Only one skill can create support tickets: " + ", ".join(f'"{n}"' for n in ticket_skills) + ".",
        ))

    # Action-level checks (R5, R6, R7, R10b, R11)
    actions = _walk_actions(config.get("c_forms_selected"))
    known_skills = set(topic_names)
    trigger_codes: Dict[str, int] = {}
    action_names: Dict[str, int] = {}
    for a in actions:
        action_names[a.name] = action_names.get(a.name, 0) + 1
        if a.trigger_kind == "bot_decides" and a.trigger_code:
            trigger_codes[a.trigger_code] = trigger_codes.get(a.trigger_code, 0) + 1

        # R5 — belongs_to references unknown skill
        for s in a.belongs_to:
            if s not in known_skills:
                issues.append(Issue(
                    severity="warning",
                    key=f"R5_action_orphan_{a.name}_{s}",
                    section="forms",
                    message=f'Action "{a.name}" is attached to skill "{s}", which doesn\'t exist.',
                ))

        # R6 — show_form with 0 fields (custom preset only)
        if a.kind == "show_form" and a.form_preset == "custom" and a.form_field_count == 0:
            issues.append(Issue(
                severity="warning",
                key=f"R6_form_no_fields_{a.name}",
                section="forms",
                message=f'Action "{a.name}" shows a form but has no fields.',
            ))

        # R7 — alert with no recipients. Mirrors the TS validator's
        # ``if (a.alert && a.alert.recipients.length === 0)``: fire iff the
        # trigger carries any alert config but no recipients resolved.
        if a.has_alert and not a.alert_recipients:
            issues.append(Issue(
                severity="warning",
                key=f"R7_alert_no_recipients_{a.name}",
                section="forms",
                message=f'Action "{a.name}" sends an alert but has no recipients.',
            ))

    # R11 — duplicate trigger codes
    for code, count in trigger_codes.items():
        if count > 1:
            issues.append(Issue(
                severity="error",
                key=f"R11_dup_trigger_{code}",
                section="forms",
                message=f'Trigger code "{code}" is used by {count} actions. The bot will only fire one.',
            ))

    # R10b — duplicate action names
    for n, count in action_names.items():
        if count > 1:
            issues.append(Issue(
                severity="error",
                key=f"R10b_dup_action_{n}",
                section="forms",
                message=f'Two actions share the name "{n}". Saved config keeps only the last.',
            ))

    # R8 — aggressive embedding threshold
    threshold = _as_num(rag.get("embedding_threshold"))
    if threshold is not None and threshold > 0.5:
        issues.append(Issue(
            severity="info",
            key="R8_high_threshold",
            section="rag",
            message=f"Embedding threshold {threshold} is high — many relevant hits may be filtered out.",
        ))

    # R12 — daily token cap without per-user rate limit
    if (
        _as_num(limits.get("daily_token_cap")) is not None
        and _as_num(limits.get("messages_per_minute_per_user")) is None
    ):
        issues.append(Issue(
            severity="warning",
            key="R12_token_cap_no_rate_limit",
            section="limits",
            message="Daily token cap is set but no per-user rate limit. A single visitor could burn the cap quickly.",
        ))

    # R14 — wildcard origin
    allowed_origins = limits.get("widget_allowed_origins") if isinstance(limits.get("widget_allowed_origins"), list) else []
    if "*" in allowed_origins:
        issues.append(Issue(
            severity="info",
            key="R14_wildcard_origin",
            section="limits",
            message="Widget allows embedding on any origin (`*`). Lock this down before going to production.",
        ))

    # R15 — blank welcome + no skills
    if not _as_str(global_prompts.get("welcome_message")).strip() and not topic_names:
        issues.append(Issue(
            severity="warning",
            key="R15_blank_welcome_empty_bot",
            section="identity",
            message="Visitors will land on a blank chat with no welcome message and no skills.",
        ))

    issues.extend(_field_format_issues(config))
    return issues


# ---------------------------------------------------------------------------
# Field-format rules (R16–R23). Malformed single values; the save route
# always blocks on these, independent of the workspace save gate.
# ---------------------------------------------------------------------------
FIELD_FORMAT_RULE_PREFIXES = ("R16_", "R17_", "R18_", "R19_", "R20_", "R21_", "R22_", "R23_", "R24_", "R25_")

_EMAIL_RE = re.compile(r"^[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+$")
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
# CSS colour functions whose arguments are 3–4 numeric components
# (number / percentage / angle / ``none``) separated by commas, spaces
# or a ``/`` before alpha. Out-of-range components are valid CSS (the
# browser clamps them), so only the shape is checked.
_NUM = r"(?:[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?(?:%|deg|rad|grad|turn)?|none)"
_FUNC_COLOR_RE = re.compile(
    rf"^(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\(\s*{_NUM}(?:\s*[,/]\s*{_NUM}|\s+{_NUM}){{2,3}}\s*\)$",
    re.IGNORECASE,
)
# ``var(--x)`` / ``var(--x, fallback)``, ``color(...)`` and
# ``color-mix(...)``: allowed as long as nothing in them could escape the
# declaration they're inlined into.
_VAR_COLOR_RE = re.compile(r"^var\(\s*--[A-Za-z0-9_-]+\s*(?:,[^;{}<>]*)?\)$")
_OTHER_FUNC_COLOR_RE = re.compile(r"^(?:color|color-mix)\([^;{}<>]+\)$", re.IGNORECASE)
_NAMED_COLORS = frozenset("""
    aliceblue antiquewhite aqua aquamarine azure beige bisque black
    blanchedalmond blue blueviolet brown burlywood cadetblue chartreuse
    chocolate coral cornflowerblue cornsilk crimson cyan darkblue darkcyan
    darkgoldenrod darkgray darkgreen darkgrey darkkhaki darkmagenta
    darkolivegreen darkorange darkorchid darkred darksalmon darkseagreen
    darkslateblue darkslategray darkslategrey darkturquoise darkviolet
    deeppink deepskyblue dimgray dimgrey dodgerblue firebrick floralwhite
    forestgreen fuchsia gainsboro ghostwhite gold goldenrod gray green
    greenyellow grey honeydew hotpink indianred indigo ivory khaki lavender
    lavenderblush lawngreen lemonchiffon lightblue lightcoral lightcyan
    lightgoldenrodyellow lightgray lightgreen lightgrey lightpink
    lightsalmon lightseagreen lightskyblue lightslategray lightslategrey
    lightsteelblue lightyellow lime limegreen linen magenta maroon
    mediumaquamarine mediumblue mediumorchid mediumpurple mediumseagreen
    mediumslateblue mediumspringgreen mediumturquoise mediumvioletred
    midnightblue mintcream mistyrose moccasin navajowhite navy oldlace olive
    olivedrab orange orangered orchid palegoldenrod palegreen paleturquoise
    palevioletred papayawhip peachpuff peru pink plum powderblue purple
    rebeccapurple red rosybrown royalblue saddlebrown salmon sandybrown
    seagreen seashell sienna silver skyblue slateblue slategray slategrey
    snow springgreen steelblue tan teal thistle tomato turquoise violet
    wheat white whitesmoke yellow yellowgreen transparent currentcolor
""".split())
_THEME_COLOR_FIELDS = (
    ("launcher_background", "Launcher background"),
    ("container_background", "Container background"),
    ("header_background", "Header background"),
    ("header_foreground", "Header foreground"),
    ("user_message_background", "User message background"),
    ("user_message_foreground", "User message foreground"),
    ("bot_message_background", "Bot message background"),
    ("bot_message_foreground", "Bot message foreground"),
)


def is_http_url(value: str) -> bool:
    """``http(s)://`` with a host and no whitespace."""
    if not value or any(c.isspace() for c in value):
        return False
    parsed = urlparse(value)
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def is_logo_url(value: str) -> bool:
    """An ``http(s)://`` URL, a protocol-relative ``//host/...`` URL, a
    path on the embedding site (``/logo.png``, ``./logo.png``), or an
    inline ``data:image/`` URI."""
    if not value or any(c.isspace() for c in value):
        return False
    if value.startswith("data:image/"):
        return True
    if value.startswith("//"):
        return is_http_url("https:" + value)
    if value.startswith(("/", "./", "../")):
        return True
    return is_http_url(value)


def _value_at(config: Dict[str, Any], path: str) -> Any:
    node: Any = config
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def blocking_format_issues(
    issues: List[Issue], after: Dict[str, Any], before: Optional[Dict[str, Any]]
) -> List[Issue]:
    """Field-format errors that should stop a save of ``after`` over
    ``before``: those on a value the save introduces or changes. A value
    already stored that fails a newer or stricter rule still shows up as
    an error in the editor, but doesn't hold every unrelated save hostage."""
    out: List[Issue] = []
    for i in issues:
        if i.severity != "error" or not i.key.startswith(FIELD_FORMAT_RULE_PREFIXES):
            continue
        if before is not None and i.field and _value_at(before, i.field) == _value_at(after, i.field):
            continue
        out.append(i)
    return out


def is_valid_color(value: str) -> bool:
    """Hex, CSS named colour, a colour function, or a ``var()`` reference."""
    v = value.strip()
    if v.lower() in _NAMED_COLORS:
        return True
    if v.count("(") != v.count(")"):
        return False
    return any(r.match(v) for r in (_HEX_COLOR_RE, _FUNC_COLOR_RE, _VAR_COLOR_RE, _OTHER_FUNC_COLOR_RE))


def _present(v: Any) -> bool:
    return v is not None and not (isinstance(v, str) and not v.strip())


def _field_format_issues(config: Dict[str, Any]) -> List[Issue]:
    issues: List[Issue] = []
    widget = _as_obj(config.get("widget"))
    theme = _as_obj(widget.get("theme"))
    llm = _as_obj(config.get("llm"))
    rag = _as_obj(config.get("rag"))
    limits = _as_obj(config.get("limits"))

    support_email = config.get("support_email")
    if _present(support_email):
        bad = [p.strip() for p in str(support_email).split(",") if not _EMAIL_RE.match(p.strip())]
        if bad:
            issues.append(Issue(
                severity="error",
                key="R16_invalid_support_email",
                section="identity",
                message=f'Support email "{bad[0]}" is not a valid email address.',
                field="support_email",
            ))

    from services.widget_icons import ICON_FIELDS, ICON_HOSTS_ENV, icon_host, is_icon_allowed

    for path, label in ICON_FIELDS:
        value = _value_at(config, path)
        if not _present(value):
            continue
        name = path.rsplit(".", 1)[-1]
        section = "identity" if path.startswith("widget.") else "widget"
        if not is_logo_url(str(value)):
            issues.append(Issue(
                severity="error",
                # The logo keeps its original key (the editor and older clients match on it).
                key="R17_invalid_logo_url" if name == "logo" else f"R17_invalid_icon_url_{name}",
                section=section,
                message=f"{label} URL must be an http:// or https:// address, or a path starting with /.",
                field=path,
            ))
        elif not is_icon_allowed(str(value)):
            # G10b: the visitor's browser would fetch it from an unapproved host.
            issues.append(Issue(
                severity="error",
                key=f"R25_icon_host_not_allowed_{name}",
                section=section,
                message=f"{label}: {icon_host(str(value))} isn't an approved image host for this "
                        f"deployment ({ICON_HOSTS_ENV}). Upload the image to your site and use its "
                        "path, or use an approved host.",
                field=path,
            ))

    for field, label in _THEME_COLOR_FIELDS:
        color = theme.get(field)
        if _present(color) and not is_valid_color(str(color)):
            issues.append(Issue(
                severity="error",
                key=f"R18_invalid_color_{field}",
                section="widget",
                message=f'{label} "{color}" is not a colour. Use a hex value like #1a73e8, a CSS colour name, or rgb(…).',
                field=f"widget.theme.{field}",
            ))

    endpoint = llm.get("api_endpoint")
    if _present(endpoint) and not is_http_url(str(endpoint)):
        issues.append(Issue(
            severity="error",
            key="R19_invalid_api_endpoint",
            section="llm",
            message="API endpoint must be a full http:// or https:// address.",
            field="llm.api_endpoint",
        ))
    elif _present(endpoint):
        from services.llm_settings import ALLOWLIST_ENV, endpoint_host, is_endpoint_allowed

        if not is_endpoint_allowed(str(endpoint)):
            issues.append(Issue(
                severity="error",
                key="R24_endpoint_not_allowed",
                section="llm",
                message=f"{endpoint_host(str(endpoint))} isn't an approved model endpoint for this "
                        f"deployment ({ALLOWLIST_ENV}). Ask your administrator, or use an approved one.",
                field="llm.api_endpoint",
            ))

    def _range(value: Any, lo: float, hi: float) -> bool:
        n = _as_num(value)
        return n is not None and lo <= n <= hi

    if llm.get("temperature") is not None and not _range(llm.get("temperature"), 0, 2):
        issues.append(Issue(
            severity="error",
            key="R20_temperature_range",
            section="llm",
            message="Temperature must be between 0 and 2.",
            field="llm.temperature",
        ))
    if rag.get("top_k") is not None and not _range(rag.get("top_k"), 1, 50):
        issues.append(Issue(
            severity="error",
            key="R21_top_k_range",
            section="rag",
            message="Top K must be between 1 and 50.",
            field="rag.top_k",
        ))
    if rag.get("embedding_threshold") is not None and not _range(rag.get("embedding_threshold"), 0, 1):
        issues.append(Issue(
            severity="error",
            key="R22_threshold_range",
            section="rag",
            message="Score threshold must be between 0 and 1.",
            field="rag.embedding_threshold",
        ))
    if limits.get("max_file_size_mb") is not None and not _range(limits.get("max_file_size_mb"), 1, float("inf")):
        issues.append(Issue(
            severity="error",
            key="R23_max_file_size_range",
            section="limits",
            message="Max file size must be at least 1 MB.",
            field="limits.max_file_size_mb",
        ))
    return issues


# ---------------------------------------------------------------------------
# RT* rules (runtime correctness — only server can answer these)
# ---------------------------------------------------------------------------
def _run_runtime_rules(config: Dict[str, Any], ctx: ValidationContext) -> List[Issue]:
    issues: List[Issue] = []
    llm = _as_obj(config.get("llm"))
    limits = _as_obj(config.get("limits"))

    # RT1 — no per-bot API key, no deployment fallback. Skip when we
    # weren't given either probe (the validate-without-save endpoint may
    # call us with neither set; that's an "unknown" not a "broken").
    if ctx.has_bot_api_key is not None and ctx.has_deployment_api_key is not None:
        if not ctx.has_bot_api_key and not ctx.has_deployment_api_key:
            from services.llm_settings import REQUIRE_BOT_KEY_ENV, per_bot_key_required

            message = (
                "No LLM API key set for this bot. This deployment requires each bot to have its own "
                f"key ({REQUIRE_BOT_KEY_ENV}), so the bot won't answer until you add one."
                if per_bot_key_required() else
                "No LLM API key set for this bot and no deployment-wide fallback configured. Chat will "
                "fail with a 4xx the moment a visitor sends a message.")
            issues.append(Issue(
                severity="error",
                key="RT1_missing_api_key",  # gitleaks:allow (rule name, not a secret)
                section="llm",
                message=message,
            ))

    # RT4 / RT5 — no model or endpoint for this bot and no deployment
    # default (MODEL / OPENAI_BASE_URL). There is no built-in fallback, so
    # the bot refuses to answer (services/llm_settings.py).
    if ctx.has_deployment_model is not None and not _as_str(llm.get("model")).strip() \
            and not ctx.has_deployment_model:
        issues.append(Issue(
            severity="error",
            key="RT4_missing_model",
            section="llm",
            message="No model set for this bot and no deployment default. The bot will refuse to answer until a model is chosen.",
        ))
    if ctx.has_deployment_endpoint is not None and not _as_str(llm.get("api_endpoint")).strip() \
            and not ctx.has_deployment_endpoint:
        issues.append(Issue(
            severity="error",
            key="RT5_missing_endpoint",
            section="llm",
            message="No API endpoint set for this bot and no deployment default. The bot will refuse to answer until an endpoint is set.",
        ))

    # RT2 — no widget origins configured. Empty is the default for new
    # bots and means only this app's own pages (preview / test link) can
    # load the widget; a customer-site embed is refused until listed.
    allowed_origins = limits.get("widget_allowed_origins") if isinstance(limits.get("widget_allowed_origins"), list) else []
    if len(allowed_origins) == 0:
        issues.append(Issue(
            severity="warning",
            key="RT2_widget_origins_empty",
            section="limits",
            message="No widget origins are allowed yet, so the widget only works on this app's own preview and test pages. Add the sites you embed it on (e.g. https://www.example.com).",
        ))

    # RT3 — model name not in the known list. We only fire when the
    # caller passed a known-models set; otherwise we can't tell.
    model = _as_str(llm.get("model")).strip()
    if model and ctx.known_model_names is not None and model not in ctx.known_model_names:
        issues.append(Issue(
            severity="warning",
            key="RT3_unrecognized_model",
            section="llm",
            message=f'Model "{model}" isn\'t in the provider\'s known list. The chat endpoint will surface the provider error when a visitor hits it.',
        ))

    return issues


# ---------------------------------------------------------------------------
# Probes — called by routes/admin_bot_dashboard.py when it knows the bot
# ---------------------------------------------------------------------------
def has_deployment_api_key() -> bool:
    """True iff bots may fall back to a deployment-wide LLM key: one
    (``OPENAI_API_KEY``) is set and ``REQUIRE_PER_BOT_LLM_KEY`` is off.
    See ``services/llm_settings.py`` for how fallbacks apply."""
    from services.llm_settings import bot_fallback_api_key
    return bot_fallback_api_key() is not None


def has_deployment_model() -> bool:
    from services.llm_settings import deployment_model
    return deployment_model() is not None


def has_deployment_endpoint() -> bool:
    from services.llm_settings import deployment_endpoint
    return deployment_endpoint() is not None


def probe_bot_api_key(bot_id: str) -> bool:
    """True iff the bot has an encrypted API key set. Importing the bots
    model lazily keeps this module side-effect-free at import time."""
    try:
        from models.bots import Bots
        bot = Bots.get_by_id(bot_id)
        return bool(bot and bot.api_key_encrypted)
    except Exception:
        log.exception("probe_bot_api_key failed bot=%s", bot_id)
        return False


__all__ = [
    "FIELD_FORMAT_RULE_PREFIXES",
    "Issue",
    "IssueSection",
    "IssueSeverity",
    "ValidationContext",
    "count_by_severity",
    "group_issues",
    "has_deployment_api_key",
    "has_deployment_endpoint",
    "has_deployment_model",
    "is_http_url",
    "is_logo_url",
    "blocking_format_issues",
    "is_valid_color",
    "probe_bot_api_key",
    "validate_config",
]
