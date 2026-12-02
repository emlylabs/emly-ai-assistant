"use client";

import { FormEvent, useCallback, useEffect, useState } from "react";
import { useBot } from "@/components/BotShell";
import {
  ApiError,
  HelpdeskCatalog,
  HelpdeskChoice,
  HelpdeskConnection,
  HelpdeskField,
  HelpdeskProviderInfo,
  api,
} from "@/lib/api";
import { ZOHO_AUTH_HOSTS, formatWhen, isHttpsUrlOnHosts } from "@/lib/integrations";

const HELPDESK_ERRORS: Record<string, string> = {
  denied: "Zoho did not grant access. Start the connection again.",
  exchange:
    "The authorization code could not be exchanged. Check the client id, secret and data center, and that the redirect URL matches.",
  state: "That connection attempt expired. Start it again.",
  missing: "Save a client id and client secret before connecting.",
};

type Draft = Record<string, string>;

/** Saved, non-secret values from the connection. Secrets always start blank. */
function draftFor(provider: HelpdeskProviderInfo, row: HelpdeskConnection | undefined): Draft {
  const saved: Record<string, string | null | undefined> = {
    subdomain: row?.subdomain,
    account_email: row?.account_email,
    client_id: row?.client_id,
    data_center: row?.data_center,
  };
  const draft: Draft = {};
  for (const field of provider.fields) {
    if (field.kind === "secret") draft[field.key] = "";
    else draft[field.key] = saved[field.key] || (field.kind === "select" ? field.options?.[0]?.value ?? "" : "");
  }
  return draft;
}

function hasSavedSecret(field: HelpdeskField, row: HelpdeskConnection | null): boolean {
  if (!row) return false;
  return field.key === "client_secret" ? row.has_secret : row.has_token;
}

function isDirty(provider: HelpdeskProviderInfo, draft: Draft, row: HelpdeskConnection | null): boolean {
  const saved = draftFor(provider, row ?? undefined);
  return provider.fields.some((f) =>
    f.kind === "secret" ? (draft[f.key] || "").trim() !== "" : (draft[f.key] || "").trim() !== saved[f.key]
  );
}

function canSave(provider: HelpdeskProviderInfo, draft: Draft, row: HelpdeskConnection | null): boolean {
  return provider.fields.every((f) => {
    if (!f.required) return true;
    if (f.kind === "secret") return hasSavedSecret(f, row) || (draft[f.key] || "").trim() !== "";
    return (draft[f.key] || "").trim() !== "";
  });
}

export default function BotHelpdeskPage() {
  const { bot, currentRole } = useBot();
  const [superadmin, setSuperadmin] = useState(false);
  const [catalog, setCatalog] = useState<HelpdeskCatalog | null>(null);
  const [connections, setConnections] = useState<HelpdeskConnection[]>([]);
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [banner, setBanner] = useState<string | null>(null);
  const [bannerOk, setBannerOk] = useState(true);
  const [copied, setCopied] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);

  const writable = superadmin || currentRole === "owner" || currentRole === "admin";

  useEffect(() => {
    let cancelled = false;
    api
      .me()
      .then((me) => {
        if (!cancelled) setSuperadmin(Boolean(me.is_superadmin));
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    if (params.get("helpdesk") === "connected") {
      setBannerOk(true);
      setBanner("Signed in to Zoho Desk. Check the organization and department below, then save.");
    }
    const code = params.get("helpdesk_error");
    if (code) {
      setBannerOk(false);
      setBanner(HELPDESK_ERRORS[code] || "Could not connect.");
    }
  }, []);

  const reload = useCallback(
    async (keepDrafts: boolean) => {
      const [nextCatalog, nextConnections] = await Promise.all([
        api.helpdeskCatalog(),
        api.listHelpdeskConnections(bot.slug),
      ]);
      setCatalog(nextCatalog);
      setConnections(nextConnections);
      setDrafts((prev) => {
        const next: Record<string, Draft> = {};
        for (const provider of nextCatalog.providers) {
          const row = nextConnections.find((item) => item.provider === provider.id);
          next[provider.id] = keepDrafts && prev[provider.id] ? prev[provider.id] : draftFor(provider, row);
        }
        return next;
      });
    },
    [bot.slug]
  );

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    reload(true)
      .catch((err: unknown) => {
        if (!cancelled) setError(err instanceof Error ? err.message : "Failed to load helpdesk settings");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [reload]);

  function say(ok: boolean, message: string) {
    setBannerOk(ok);
    setBanner(message);
  }

  async function run(provider: string, work: () => Promise<void>, fallback: string) {
    setBusy(provider);
    setBanner(null);
    try {
      await work();
    } catch (err) {
      say(false, err instanceof ApiError ? err.message : fallback);
    } finally {
      setBusy(null);
    }
  }

  function updateDraft(provider: string, key: string, value: string) {
    setDrafts((prev) => ({ ...prev, [provider]: { ...(prev[provider] || {}), [key]: value } }));
  }

  async function copy(text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      say(false, "Could not copy. Select the redirect URL and copy it manually.");
    }
  }

  function onSave(event: FormEvent, provider: HelpdeskProviderInfo) {
    event.preventDefault();
    const draft = drafts[provider.id] || {};
    const body: Record<string, string | undefined> = {};
    for (const field of provider.fields) {
      const value = (draft[field.key] || "").trim();
      body[field.key] = field.kind === "secret" ? value || undefined : value;
    }
    return run(
      provider.id,
      async () => {
        const saved = await api.saveHelpdeskCredentials(bot.slug, provider.id, body);
        await reload(false);
        if (provider.auth_type === "oauth") {
          say(true, "Saved. Connect to finish sign-in. Saving clears any previous sign-in.");
        } else if (saved.status === "connected") {
          say(true, `Saved and checked. ${provider.name} accepted the credentials.`);
        } else {
          say(false, `Saved, but ${provider.name} did not accept them: ${saved.last_error || "unknown error"}`);
        }
      },
      "Could not save"
    );
  }

  function onTest(provider: HelpdeskProviderInfo) {
    return run(
      provider.id,
      async () => {
        const row = await api.testHelpdesk(bot.slug, provider.id);
        await reload(true);
        if (row.status === "connected") say(true, `${provider.name} accepted the credentials.`);
        else say(false, row.last_error || `${provider.name} did not accept the credentials.`);
      },
      "Could not check the connection"
    );
  }

  function onConnect(provider: HelpdeskProviderInfo) {
    return run(
      provider.id,
      async () => {
        const { authorize_url: url } = await api.startHelpdeskOAuth(bot.slug, provider.id);
        if (!isHttpsUrlOnHosts(url, ZOHO_AUTH_HOSTS)) {
          say(false, `The authorization URL was not for ${provider.name}, so it was not opened.`);
          return;
        }
        window.location.assign(url);
      },
      "Could not start the connection"
    );
  }

  function onDisconnect(provider: HelpdeskProviderInfo) {
    if (!window.confirm(`Disconnect ${provider.name}? Forms will stop opening tickets there.`)) return;
    return run(
      provider.id,
      async () => {
        await api.disconnectHelpdesk(bot.slug, provider.id);
        await reload(false);
        say(true, `${provider.name} disconnected.`);
      },
      "Could not disconnect"
    );
  }

  return (
    <div>
      <div className="header">
        <div>
          <h1>Helpdesk</h1>
          <p className="muted" style={{ margin: "4px 0 0" }}>
            Connect Zendesk, Freshdesk or Zoho Desk. Tickets are created two ways: a form you link to a
            helpdesk (in the form&apos;s settings), or a <strong>Create support ticket</strong> skill (Config →
            Skills), where the bot offers a ticket in chat and, if the visitor agrees, files an AI-written
            summary of the conversation, Closed if the problem was solved and Open if not. Tickets from the
            same chat are merged into one.
          </p>
        </div>
      </div>

      {banner && (
        <div className={bannerOk ? "banner" : "banner warning"} role="status" style={{ marginBottom: 16 }}>
          {banner}
        </div>
      )}
      {error && (
        <div className="error" role="alert">
          {error}
        </div>
      )}
      {loading && <p className="muted">Loading…</p>}

      {catalog?.providers.map((provider) => {
        const row = connections.find((item) => item.provider === provider.id) || null;
        const draft = drafts[provider.id] || draftFor(provider, row ?? undefined);
        const dirty = isDirty(provider, draft, row);
        const locked = !writable || busy === provider.id;
        const oauth = provider.auth_type === "oauth";
        return (
          <section className="card" key={provider.id} style={{ marginBottom: 16 }}>
            <h2 style={{ marginTop: 0 }}>{provider.name}</h2>
            {provider.requirements.length > 0 && (
              <ul>
                {provider.requirements.map((item) => (
                  <li key={item}>{item}</li>
                ))}
              </ul>
            )}
            <ol>
              {provider.steps.map((step) => (
                <li key={step}>{step}</li>
              ))}
            </ol>

            {oauth && provider.redirect_url && (
              <>
                {catalog && !catalog.public_base_configured && (
                  <div className="banner warning" style={{ marginBottom: 12 }}>
                    Set PUBLIC_BASE_URL (or APP_BASE_URL) to the origin Zoho can reach. Until then the
                    redirect URL is only right for this machine.
                  </div>
                )}
                <div className="field">
                  <label htmlFor={`${provider.id}-redirect`}>Redirect URL</label>
                  <div className="row">
                    <input id={`${provider.id}-redirect`} readOnly value={provider.redirect_url} />
                    <button type="button" className="ghost" onClick={() => copy(provider.redirect_url || "")}>
                      {copied ? "Copied" : "Copy"}
                    </button>
                  </div>
                  <p className="muted" style={{ marginTop: 6 }}>
                    Add this to the Zoho app&apos;s Authorized Redirect URIs. It has to match exactly.
                  </p>
                </div>
                <div className="field">
                  <label htmlFor={`${provider.id}-scopes`}>Scopes</label>
                  <code id={`${provider.id}-scopes`} style={{ display: "block", whiteSpace: "pre-wrap" }}>
                    {provider.scopes.join(",")}
                  </code>
                </div>
              </>
            )}

            <form onSubmit={(event) => onSave(event, provider)}>
              {provider.fields.map((field) => (
                <CredentialInput
                  key={field.key}
                  providerId={provider.id}
                  field={field}
                  value={draft[field.key] || ""}
                  saved={hasSavedSecret(field, row)}
                  disabled={locked}
                  onChange={(value) => updateDraft(provider.id, field.key, value)}
                />
              ))}
              <div className="row">
                <button type="submit" disabled={locked || !canSave(provider, draft, row)}>
                  {oauth ? "Save" : "Save and check"}
                </button>
                {oauth ? (
                  <button
                    type="button"
                    className="ghost"
                    disabled={locked || !row?.has_secret || dirty}
                    onClick={() => onConnect(provider)}
                  >
                    {row?.authorized ? "Reconnect" : "Connect"}
                  </button>
                ) : (
                  row && (
                    <button type="button" className="ghost" disabled={locked || dirty} onClick={() => onTest(provider)}>
                      Check again
                    </button>
                  )
                )}
                {row && (
                  <button type="button" className="ghost" disabled={locked} onClick={() => onDisconnect(provider)}>
                    Disconnect
                  </button>
                )}
              </div>
            </form>

            {oauth && row?.authorized && (
              <ZohoDeskDestination
                slug={bot.slug}
                row={row}
                disabled={locked}
                onSaved={async (saved) => {
                  await reload(true);
                  if (saved.ready) say(true, "Saved. Linked forms now open tickets in this department.");
                  else say(false, saved.last_error || "Saved, but Zoho Desk did not accept the department.");
                }}
                onError={(message) => say(false, message)}
              />
            )}

            <Status row={row} />
          </section>
        );
      })}
    </div>
  );
}

function CredentialInput({
  providerId,
  field,
  value,
  saved,
  disabled,
  onChange,
}: {
  providerId: string;
  field: HelpdeskField;
  value: string;
  saved: boolean;
  disabled: boolean;
  onChange: (value: string) => void;
}) {
  const id = `${providerId}-${field.key}`;
  return (
    <div className="field">
      <label htmlFor={id}>{field.label}</label>
      {field.kind === "select" ? (
        <select id={id} value={value} disabled={disabled} onChange={(event) => onChange(event.target.value)}>
          {(field.options || []).map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      ) : (
        <input
          id={id}
          type={field.kind === "secret" ? "password" : field.kind === "email" ? "email" : "text"}
          value={value}
          autoComplete={field.kind === "secret" ? "new-password" : "off"}
          placeholder={field.kind === "secret" && saved ? "Saved — paste a new value to replace it" : field.placeholder}
          disabled={disabled}
          onChange={(event) => onChange(event.target.value)}
        />
      )}
      {(field.help || field.kind === "secret") && (
        <p className="muted">
          {field.help}
          {field.kind === "secret" ? `${field.help ? " " : ""}Write-only. The saved value is never shown again.` : ""}
        </p>
      )}
    </div>
  );
}

function ZohoDeskDestination({
  slug,
  row,
  disabled,
  onSaved,
  onError,
}: {
  slug: string;
  row: HelpdeskConnection;
  disabled: boolean;
  onSaved: (saved: HelpdeskConnection) => Promise<void>;
  onError: (message: string) => void;
}) {
  const [orgs, setOrgs] = useState<HelpdeskChoice[] | null>(null);
  const [departments, setDepartments] = useState<HelpdeskChoice[] | null>(null);
  const [orgId, setOrgId] = useState(row.org_id || "");
  const [departmentId, setDepartmentId] = useState(row.department_id || "");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let cancelled = false;
    api
      .zohoDeskOrganizations(slug)
      .then((items) => {
        if (cancelled) return;
        setOrgs(items);
        setOrgId((current) => current || (items.length === 1 ? items[0].id : ""));
      })
      .catch((err: unknown) => {
        if (!cancelled) onError(err instanceof ApiError ? err.message : "Could not load Zoho Desk organizations");
      });
    return () => {
      cancelled = true;
    };
    // onError is stable enough for this one-shot load.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slug]);

  useEffect(() => {
    if (!orgId) {
      setDepartments(null);
      return;
    }
    let cancelled = false;
    api
      .zohoDeskDepartments(slug, orgId)
      .then((items) => {
        if (cancelled) return;
        setDepartments(items);
        setDepartmentId((current) =>
          items.some((d) => d.id === current) ? current : items.length === 1 ? items[0].id : ""
        );
      })
      .catch((err: unknown) => {
        if (!cancelled) onError(err instanceof ApiError ? err.message : "Could not load Zoho Desk departments");
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slug, orgId]);

  async function save() {
    setSaving(true);
    try {
      const saved = await api.saveZohoDeskSettings(slug, { org_id: orgId, department_id: departmentId || undefined });
      await onSaved(saved);
    } catch (err) {
      onError(err instanceof ApiError ? err.message : "Could not save the destination");
    } finally {
      setSaving(false);
    }
  }

  const unchanged = orgId === (row.org_id || "") && departmentId === (row.department_id || "");
  return (
    <div style={{ marginTop: 16 }}>
      <h3 style={{ marginBottom: 8 }}>Where tickets go</h3>
      <div className="field">
        <label htmlFor="zoho_desk-org">Organization</label>
        <select
          id="zoho_desk-org"
          value={orgId}
          disabled={disabled || saving || orgs === null}
          onChange={(event) => setOrgId(event.target.value)}
        >
          <option value="">{orgs === null ? "Loading…" : "Choose an organization"}</option>
          {(orgs || []).map((org) => (
            <option key={org.id} value={org.id}>
              {org.name}
            </option>
          ))}
        </select>
      </div>
      <div className="field">
        <label htmlFor="zoho_desk-dept">Department</label>
        <select
          id="zoho_desk-dept"
          value={departmentId}
          disabled={disabled || saving || !orgId || departments === null}
          onChange={(event) => setDepartmentId(event.target.value)}
        >
          <option value="">{orgId && departments === null ? "Loading…" : "Choose a department"}</option>
          {(departments || []).map((dept) => (
            <option key={dept.id} value={dept.id}>
              {dept.name}
            </option>
          ))}
        </select>
      </div>
      <button type="button" disabled={disabled || saving || !orgId || !departmentId || (unchanged && row.ready)} onClick={save}>
        Save destination
      </button>
    </div>
  );
}

function Status({ row }: { row: HelpdeskConnection | null }) {
  if (!row) return <p className="muted">Not connected.</p>;
  let summary: string;
  if (row.ready && row.status === "connected") {
    summary = "Connected. Linked forms open tickets here.";
  } else if (row.status === "error") {
    summary = "The last check or ticket failed.";
  } else if (row.auth_type === "oauth" && !row.authorized) {
    summary = "Credentials saved. Connect to finish sign-in.";
  } else if (row.auth_type === "oauth" && !row.department_id) {
    summary = "Signed in. Choose the organization and department tickets go to.";
  } else {
    summary = "Credentials saved but not yet accepted.";
  }
  return (
    <div style={{ marginTop: 16 }}>
      <p>
        {summary}
        {row.auth_type === "oauth" && row.expires_at
          ? ` Access token expires ${formatWhen(row.expires_at)}. It refreshes automatically.`
          : ""}
      </p>
      {row.last_error && (
        <p className="error" role="alert">
          {row.last_error}
        </p>
      )}
    </div>
  );
}
