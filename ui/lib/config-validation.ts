// Pure validation rules for the bot config blob. Surfaced by the
// validation panel above each section in `config/page.tsx`.
//
// This module is the *client-side preview* — instant feedback as the
// admin types. Authoritative validation lives server-side in
// `services/config_validation.py`; the publish / save gates trust the
// server. Keep the rule keys and severity tags in sync between the two.
//
// Severity contract (consumed by the publish/save gates):
//   - "error"   = blocks publish; blocks save when the workspace
//                 `validation.block_save_on_errors` flag is on
//   - "warning" = surfaces in the workspace overview + picker tooltips,
//                 but doesn't block save or publish
//   - "info"    = advisory observation, dismissible
//
// Runtime checks (missing API key with no fallback, empty origin
// allowlist, unrecognized model) only live on the server (the RT*
// family in `services/config_validation.py`) because the client can't
// read encrypted keys or deployment envs.
//
// Adding a rule: append to `validateConfig`, mirror it in the Python
// validator, and document it in ux-redesign.md §X.1.

import { Action, actionsFromConfig } from "@/lib/actions";

export type IssueSeverity = "error" | "warning" | "info";

export type Issue = {
  severity: IssueSeverity;
  /** Stable id for dismissal / dedupe. */
  key: string;
  /** Tab to navigate to on click. */
  section: "identity" | "widget" | "topics" | "forms" | "llm" | "rag" | "limits" | "raw" | "knowledge";
  message: string;
  /** Optional CTA the panel renders next to the message. */
  cta?: { label: string; href?: string; tab?: string };
};

type Cfg = Record<string, unknown>;

function asObj(v: unknown): Record<string, unknown> {
  return v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {};
}

function str(v: unknown): string {
  return typeof v === "string" ? v : "";
}

// Numeric strings ("0.7") count: the server schema coerces them, so the
// rules judge the value that's saved (mirrors ``_as_num`` in Python).
function num(v: unknown): number | undefined {
  if (typeof v === "string" && /^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(v.trim())) v = Number(v);
  return typeof v === "number" && Number.isFinite(v) ? v : undefined;
}

export type ValidationContext = {
  /** File count for the bot, fetched out-of-band by the page. */
  fileCount?: number;
  /** Bot slug, used to build absolute hrefs for CTAs. */
  botSlug?: string;
};

export function validateConfig(config: Cfg, ctx: ValidationContext = {}): Issue[] {
  const issues: Issue[] = [];
  const topics = asObj(config.topics);
  const topicNames = Object.keys(topics);
  const globalPrompts = asObj(config.global_prompts);
  const limits = asObj(config.limits);
  const rag = asObj(config.rag);

  // R13 — empty bot
  if (topicNames.length === 0) {
    issues.push({
      severity: "info",
      key: "R13_empty_bot",
      section: "topics",
      message: "This bot has no skills yet. Add at least one to enable chat.",
    });
  }

  // Per-topic checks
  const ticketSkills: string[] = [];
  for (const name of topicNames) {
    const t = asObj(topics[name]);
    // Support-ticket skill: replies come from its settings, not a prompt.
    const ticket =
      t.ticket && typeof t.ticket === "object" && !Array.isArray(t.ticket)
        ? (t.ticket as Record<string, unknown>)
        : null;
    if (ticket) ticketSkills.push(name);
    const requiresRag = Boolean(t.requires_rag);
    const skipSlotFilling = Boolean(t.skip_slot_filling);
    const slots = Array.isArray(t.slots) ? (t.slots as Record<string, unknown>[]) : [];
    const prompts = asObj(t.prompts);
    const llmResponse = str(prompts.llm_response).trim();

    // R1 — empty prompt
    if (!llmResponse && !ticket) {
      issues.push({
        severity: "error",
        key: `R1_empty_prompt_${name}`,
        section: "topics",
        message: `Skill "${name}" has no response prompt. The bot will fall back to a generic reply.`,
      });
    }

    // R2 — RAG enabled but no files
    if (requiresRag && ctx.fileCount === 0) {
      issues.push({
        severity: "error",
        key: `R2_rag_no_files_${name}`,
        section: "topics",
        message: `Skill "${name}" answers from your knowledge base, but no files are uploaded yet.`,
        cta: { label: "Upload files", href: ctx.botSlug ? `/bots/${ctx.botSlug}/files` : undefined },
      });
    }

    // R3 — collect info but 0 fields
    if (!skipSlotFilling && slots.length === 0) {
      issues.push({
        severity: "warning",
        key: `R3_no_fields_${name}`,
        section: "topics",
        message: `Skill "${name}" is set to collect information but has no fields defined.`,
      });
    }

    // R4 — collects fields but prompt missing {filled_slots}
    if (slots.length > 0 && llmResponse && !llmResponse.includes("{filled_slots}") && !ticket) {
      issues.push({
        severity: "warning",
        key: `R4_no_filled_slots_${name}`,
        section: "topics",
        message: `Skill "${name}" collects fields but its prompt doesn't reference {filled_slots} (will be appended automatically).`,
      });
    }

    // R9 — required slot in skip_slot_filling skill
    if (skipSlotFilling) {
      const requiredSlots = slots.filter((s) => s && (s as Record<string, unknown>).required);
      if (requiredSlots.length > 0) {
        issues.push({
          severity: "warning",
          key: `R9_skip_slot_with_required_${name}`,
          section: "topics",
          message: `Skill "${name}" has required fields but is set to skip information collection — those fields won't be asked.`,
        });
      }
    }
  }

  // Action-level checks (R5, R6, R7, R10, R11)
  let actions: Action[];
  try {
    actions = actionsFromConfig(config.c_forms_selected);
  } catch {
    actions = [];
  }
  const knownSkills = new Set(topicNames);
  const triggerCodes = new Map<string, number>();
  const actionNames = new Map<string, number>();

  for (const a of actions) {
    actionNames.set(a.name, (actionNames.get(a.name) ?? 0) + 1);
    if (a.trigger.kind === "bot_decides" && a.trigger.code) {
      triggerCodes.set(a.trigger.code, (triggerCodes.get(a.trigger.code) ?? 0) + 1);
    }
    // R5 — belongs_to references unknown skill
    for (const s of a.belongsTo) {
      if (!knownSkills.has(s)) {
        issues.push({
          severity: "warning",
          key: `R5_action_orphan_${a.name}_${s}`,
          section: "forms",
          message: `Action "${a.name}" is attached to skill "${s}", which doesn't exist.`,
        });
      }
    }
    // R6 — show_form with 0 fields
    if (a.kind === "show_form" && a.form && a.form.preset === "custom" && a.form.fields.length === 0) {
      issues.push({
        severity: "warning",
        key: `R6_form_no_fields_${a.name}`,
        section: "forms",
        message: `Action "${a.name}" shows a form but has no fields.`,
      });
    }
    // R7 — alert with no recipients
    if (a.alert && a.alert.recipients.length === 0) {
      issues.push({
        severity: "warning",
        key: `R7_alert_no_recipients_${a.name}`,
        section: "forms",
        message: `Action "${a.name}" sends an alert but has no recipients.`,
      });
    }
  }
  for (const name of ticketSkills) {
    const ticket = asObj(asObj(topics[name]).ticket);
    // R14 — ticket skill with no helpdesk picked
    if (!Array.isArray(ticket.helpdesk_providers) || ticket.helpdesk_providers.length === 0) {
      issues.push({
        severity: "warning",
        key: `R14_ticket_no_helpdesk_${name}`,
        section: "topics",
        message: `Skill "${name}" creates support tickets but no helpdesk is picked, so none will be created.`,
      });
    }
    // R16 — fallback requester isn't an email
    const fallback = str(ticket.fallback_email).trim();
    if (fallback && !EMAIL_RE.test(fallback)) {
      issues.push({
        severity: "error",
        key: `R16_ticket_bad_fallback_${name}`,
        section: "topics",
        message: `Skill "${name}": the fallback email "${fallback}" isn't a valid email address.`,
      });
    }
  }
  // R15 — more than one support-ticket skill
  if (ticketSkills.length > 1) {
    issues.push({
      severity: "error",
      key: "R15_multiple_ticket_skills",
      section: "topics",
      message: "Only one skill can create support tickets: " + ticketSkills.map((n) => `"${n}"`).join(", ") + ".",
    });
  }
  // R10 — duplicate skill names (shouldn't happen via UI; possible via Raw JSON)
  const seenSkillNames = new Set<string>();
  for (const n of topicNames) {
    if (seenSkillNames.has(n)) {
      issues.push({
        severity: "error",
        key: `R10_dup_skill_${n}`,
        section: "topics",
        message: `Two skills share the name "${n}". The router will only see one.`,
      });
    }
    seenSkillNames.add(n);
  }
  // R11 — duplicate trigger codes
  for (const [code, count] of triggerCodes) {
    if (count > 1) {
      issues.push({
        severity: "error",
        key: `R11_dup_trigger_${code}`,
        section: "forms",
        message: `Trigger code "${code}" is used by ${count} actions. The bot will only fire one.`,
      });
    }
  }
  // R10b — duplicate action names
  for (const [n, count] of actionNames) {
    if (count > 1) {
      issues.push({
        severity: "error",
        key: `R10b_dup_action_${n}`,
        section: "forms",
        message: `Two actions share the name "${n}". Saved config keeps only the last.`,
      });
    }
  }

  // R8 — aggressive embedding threshold
  const threshold = num(rag.embedding_threshold);
  if (threshold !== undefined && threshold > 0.5) {
    issues.push({
      severity: "info",
      key: "R8_high_threshold",
      section: "rag",
      message: `Embedding threshold ${threshold} is high — many relevant hits may be filtered out.`,
    });
  }

  // R12 — daily token cap without per-user rate limit
  if (num(limits.daily_token_cap) !== undefined && num(limits.messages_per_minute_per_user) === undefined) {
    issues.push({
      severity: "warning",
      key: "R12_token_cap_no_rate_limit",
      section: "limits",
      message: "Daily token cap is set but no per-user rate limit. A single visitor could burn the cap quickly.",
    });
  }

  // R14 — wildcard origin
  const allowedOrigins = Array.isArray(limits.widget_allowed_origins) ? limits.widget_allowed_origins : [];
  if (allowedOrigins.includes("*")) {
    issues.push({
      severity: "info",
      key: "R14_wildcard_origin",
      section: "limits",
      message: "Widget allows embedding on any origin (`*`). Lock this down before going to production.",
    });
  }

  // R15 — blank welcome + no skills
  if (!str(globalPrompts.welcome_message).trim() && topicNames.length === 0) {
    issues.push({
      severity: "warning",
      key: "R15_blank_welcome_empty_bot",
      section: "identity",
      message: "Visitors will land on a blank chat with no welcome message and no skills.",
    });
  }

  issues.push(...fieldFormatIssues(config));
  return issues;
}

// Field-format rules (R16–R23). The server always blocks save on these.
const EMAIL_RE = /^[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+$/;
const HEX_COLOR_RE = /^#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/;
// Mirrors services/config_validation.py: 3–4 numeric components; only the
// shape is checked (browsers clamp out-of-range values).
const NUM = String.raw`(?:[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?(?:%|deg|rad|grad|turn)?|none)`;
const FUNC_COLOR_RE = new RegExp(
  String.raw`^(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\(\s*${NUM}(?:\s*[,/]\s*${NUM}|\s+${NUM}){2,3}\s*\)$`,
  "i",
);
const VAR_COLOR_RE = /^var\(\s*--[A-Za-z0-9_-]+\s*(?:,[^;{}<>]*)?\)$/;
const OTHER_FUNC_COLOR_RE = /^(?:color|color-mix)\([^;{}<>]+\)$/i;
const NAMED_COLORS = new Set(
  `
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
`.split(/\s+/).filter(Boolean),
);
const THEME_COLOR_FIELDS: [string, string][] = [
  ["launcher_background", "Launcher background"],
  ["container_background", "Container background"],
  ["header_background", "Header background"],
  ["header_foreground", "Header foreground"],
  ["user_message_background", "User message background"],
  ["user_message_foreground", "User message foreground"],
  ["bot_message_background", "Bot message background"],
  ["bot_message_foreground", "Bot message foreground"],
];

export function isHttpUrl(value: string): boolean {
  if (!value || /\s/.test(value)) return false;
  try {
    const u = new URL(value);
    return (u.protocol === "http:" || u.protocol === "https:") && !!u.hostname;
  } catch {
    return false;
  }
}

/** An http(s) URL, a protocol-relative `//host/...` URL, a path on the
 *  embedding site (`/logo.png`, `./logo.png`), or a `data:image/` URI.
 *  Mirrors `is_logo_url` in services/config_validation.py. */
export function isLogoUrl(value: string): boolean {
  if (!value || /\s/.test(value)) return false;
  if (value.startsWith("data:image/")) return true;
  if (value.startsWith("//")) return isHttpUrl("https:" + value);
  if (value.startsWith("/") || value.startsWith("./") || value.startsWith("../")) return true;
  return isHttpUrl(value);
}

export function isValidColor(value: string): boolean {
  const v = value.trim();
  if (NAMED_COLORS.has(v.toLowerCase())) return true;
  if ((v.match(/\(/g) || []).length !== (v.match(/\)/g) || []).length) return false;
  return [HEX_COLOR_RE, FUNC_COLOR_RE, VAR_COLOR_RE, OTHER_FUNC_COLOR_RE].some((r) => r.test(v));
}

function present(v: unknown): boolean {
  return v !== undefined && v !== null && !(typeof v === "string" && !v.trim());
}

function inRange(v: unknown, lo: number, hi: number): boolean {
  const n = num(v);
  return n !== undefined && n >= lo && n <= hi;
}

function fieldFormatIssues(config: Cfg): Issue[] {
  const issues: Issue[] = [];
  const widget = asObj(config.widget);
  const theme = asObj(widget.theme);
  const llm = asObj(config.llm);
  const rag = asObj(config.rag);
  const limits = asObj(config.limits);

  if (present(config.support_email)) {
    const bad = String(config.support_email)
      .split(",")
      .map((p) => p.trim())
      .filter((p) => !EMAIL_RE.test(p));
    if (bad.length > 0) {
      issues.push({
        severity: "error",
        key: "R16_invalid_support_email",
        section: "identity",
        message: `Support email "${bad[0]}" is not a valid email address.`,
      });
    }
  }

  // Every admin-set image the widget loads (services/widget_icons.py
  // ICON_FIELDS). The server also checks WIDGET_ICON_HOSTS (R25).
  const iconFields: Array<[string, unknown, string, Issue["section"]]> = [
    ["logo", widget.logo, "Logo", "identity"],
    ["avatar", widget.avatar, "Avatar", "identity"],
    ["open_icon", config.open_icon, "Launcher icon", "widget"],
    ["close_icon", config.close_icon, "Launcher close icon", "widget"],
  ];
  for (const [name, value, label, section] of iconFields) {
    if (present(value) && !isLogoUrl(String(value))) {
      issues.push({
        severity: "error",
        key: name === "logo" ? "R17_invalid_logo_url" : `R17_invalid_icon_url_${name}`,
        section,
        message: `${label} URL must be an http:// or https:// address, or a path starting with /.`,
      });
    }
  }

  for (const [field, label] of THEME_COLOR_FIELDS) {
    const color = theme[field];
    if (present(color) && !isValidColor(String(color))) {
      issues.push({
        severity: "error",
        key: `R18_invalid_color_${field}`,
        section: "widget",
        message: `${label} "${String(color)}" is not a colour. Use a hex value like #1a73e8, a CSS colour name, or rgb(…).`,
      });
    }
  }

  if (present(llm.api_endpoint) && !isHttpUrl(String(llm.api_endpoint))) {
    issues.push({
      severity: "error",
      key: "R19_invalid_api_endpoint",
      section: "llm",
      message: "API endpoint must be a full http:// or https:// address.",
    });
  }

  if (llm.temperature !== undefined && llm.temperature !== null && !inRange(llm.temperature, 0, 2)) {
    issues.push({
      severity: "error",
      key: "R20_temperature_range",
      section: "llm",
      message: "Temperature must be between 0 and 2.",
    });
  }
  if (rag.top_k !== undefined && rag.top_k !== null && !inRange(rag.top_k, 1, 50)) {
    issues.push({
      severity: "error",
      key: "R21_top_k_range",
      section: "rag",
      message: "Top K must be between 1 and 50.",
    });
  }
  if (
    rag.embedding_threshold !== undefined &&
    rag.embedding_threshold !== null &&
    !inRange(rag.embedding_threshold, 0, 1)
  ) {
    issues.push({
      severity: "error",
      key: "R22_threshold_range",
      section: "rag",
      message: "Score threshold must be between 0 and 1.",
    });
  }
  if (
    limits.max_file_size_mb !== undefined &&
    limits.max_file_size_mb !== null &&
    !inRange(limits.max_file_size_mb, 1, Number.POSITIVE_INFINITY)
  ) {
    issues.push({
      severity: "error",
      key: "R23_max_file_size_range",
      section: "limits",
      message: "Max file size must be at least 1 MB.",
    });
  }
  return issues;
}

export function groupIssues(issues: Issue[]): Record<IssueSeverity, Issue[]> {
  const out: Record<IssueSeverity, Issue[]> = { error: [], warning: [], info: [] };
  for (const i of issues) out[i.severity].push(i);
  return out;
}
