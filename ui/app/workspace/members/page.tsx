"use client";

/**
 * Members of the current workspace and its pending invitations.
 *
 * Who sees what (enforced server-side; the UI only hides what would 403):
 *  - Superadmin: invite Workspace Admins or Bot Admins, change roles,
 *    remove anyone.
 *  - Workspace Admin: invite Bot Admins, set a Bot Admin's bots, remove
 *    Bot Admins.
 *  - Nobody changes or removes the superadmin's row or their own. Each
 *    row's ``can_*`` flags come from the server, which enforces the same.
 *  - Bot Admin: no access to this page.
 */
import { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { Mail, RotateCw, Trash2, UserPlus } from "lucide-react";
import AdminShell from "@/components/AdminShell";
import Modal from "@/components/Modal";
import {
  Bot,
  InviteResult,
  InviteRole,
  WorkspaceInvite,
  WorkspaceMember,
  api,
} from "@/lib/api";
import { relativeTime } from "@/lib/aggregations";
import { useWorkspace } from "@/lib/workspace";

const RESULT_LABEL: Record<InviteResult["status"], string> = {
  invited: "Invited",
  updated: "Invite updated and re-sent",
  already_member: "Already has this access",
  already_invited: "Already invited as Workspace Admin by the superadmin",
  is_superadmin: "Is the superadmin (not invitable)",
  invalid: "Not a valid email address",
  resent: "Re-sent",
};

const ROLE_LABEL: Record<WorkspaceMember["role"], string> = {
  superadmin: "Superadmin",
  admin: "Workspace Admin",
  member: "Bot Admin",
};

const ERROR_TEXT: Record<string, string> = {
  cannot_invite_role: "Only the superadmin can invite Workspace Admins.",
  not_workspace_admin: "You need to be a Workspace Admin of this workspace.",
  invalid_bot: "One of the selected bots isn't in this workspace.",
  bot_required: "Pick at least one bot for a Bot Admin.",
  too_many_emails: "Too many addresses at once; send at most 50.",
  cannot_change_role: "Only the superadmin can change roles.",
  cannot_remove_workspace_admin: "Only the superadmin can remove another Workspace Admin.",
  cannot_change_superadmin: "The superadmin's access can't be changed.",
  cannot_remove_superadmin: "The superadmin can't be removed.",
  cannot_change_self: "You can't change your own role or bots.",
  cannot_remove_self: "You can't remove yourself.",
  rate_limited: "Too many invitations; wait a while and try again.",
};

function errorText(err: unknown, fallback: string): string {
  const detail = (err as { detail?: unknown })?.detail;
  if (detail && typeof detail === "object" && "code" in (detail as object)) {
    const code = String((detail as { code: string }).code);
    return ERROR_TEXT[code] ?? code.replace(/_/g, " ");
  }
  return err instanceof Error ? err.message : fallback;
}

export default function WorkspaceMembersPage() {
  const { workspace, isSuperadmin, isWorkspaceAdmin, me } = useWorkspace();
  const [members, setMembers] = useState<WorkspaceMember[] | null>(null);
  const [invites, setInvites] = useState<WorkspaceInvite[]>([]);
  const [bots, setBots] = useState<Bot[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [inviteOpen, setInviteOpen] = useState(false);
  const [editing, setEditing] = useState<WorkspaceMember | null>(null);

  const wsId = workspace?.id;

  const refresh = useCallback(async () => {
    if (!wsId) return;
    setLoading(true);
    setError(null);
    try {
      const [res, botList] = await Promise.all([
        api.listWorkspaceMembers(wsId),
        api.listBots(wsId),
      ]);
      setMembers(res.members);
      setInvites(res.invites);
      setBots(botList);
    } catch (err) {
      setError(errorText(err, "Failed to load members"));
    } finally {
      setLoading(false);
    }
  }, [wsId]);

  useEffect(() => {
    if (isWorkspaceAdmin) refresh();
    else setLoading(false);
  }, [refresh, isWorkspaceAdmin]);

  async function onRemove(m: WorkspaceMember) {
    if (!wsId) return;
    const what = ROLE_LABEL[m.role];
    if (!confirm(`Remove ${m.email} (${what}) from ${workspace?.name}? Their account stays; they lose access to this workspace.`)) return;
    try {
      await api.removeWorkspaceMember(wsId, m.admin_id);
      setNotice(`${m.email} removed.`);
      await refresh();
    } catch (err) {
      setError(errorText(err, "Remove failed"));
    }
  }

  async function onRoleChange(m: WorkspaceMember, role: "admin" | "member") {
    if (!wsId || role === m.role) return;
    if (role === "member") {
      // A Bot Admin needs at least one bot; open the editor instead.
      setEditing({ ...m, role: "member" });
      return;
    }
    try {
      await api.updateWorkspaceMember(wsId, m.admin_id, { role });
      await refresh();
    } catch (err) {
      setError(errorText(err, "Role change failed"));
    }
  }

  async function onRevoke(inv: WorkspaceInvite) {
    if (!wsId) return;
    if (!confirm(`Revoke the invitation for ${inv.email}?`)) return;
    try {
      await api.revokeWorkspaceInvite(wsId, inv.id);
      await refresh();
    } catch (err) {
      setError(errorText(err, "Revoke failed"));
    }
  }

  async function onResend(inv: WorkspaceInvite) {
    if (!wsId) return;
    try {
      const r = await api.resendWorkspaceInvite(wsId, inv.id);
      setNotice(r.email_queued ? `Invitation re-sent to ${inv.email}.` : "The email couldn't be sent: email isn't set up on the server.");
    } catch (err) {
      setError(errorText(err, "Resend failed"));
    }
  }

  if (me && !isWorkspaceAdmin) {
    return (
      <AdminShell>
        <div className="card narrow" style={{ padding: 24 }}>
          <p style={{ marginTop: 0 }}>Only Workspace Admins can manage members.</p>
          <Link href="/bots">Back to bots</Link>
        </div>
      </AdminShell>
    );
  }

  return (
    <AdminShell>
      <div className="header">
        <div>
          <h1>Members{workspace ? ` · ${workspace.name}` : ""}</h1>
          <div className="muted" style={{ fontSize: 13, marginTop: 4 }}>
            Workspace Admins manage everything in this workspace. Bot Admins configure only the bots assigned to them.
          </div>
        </div>
        <div className="row">
          <button className="ghost" onClick={refresh} disabled={loading}>Reload</button>
          <button onClick={() => setInviteOpen(true)} disabled={!workspace}>
            <UserPlus size={14} strokeWidth={1.75} /> Invite
          </button>
        </div>
      </div>

      {error && <div className="error" role="alert">{error}</div>}
      {notice && <div className="notice" role="status" onClick={() => setNotice(null)}>{notice}</div>}

      {loading && !members ? (
        <p className="muted">Loading…</p>
      ) : (
        <>
          <div className="card" style={{ padding: 0 }}>
            <div className="table-scroll"><table className="table">
              <thead>
                <tr>
                  <th>Person</th>
                  <th>Role</th>
                  <th>Bots</th>
                  <th>Last sign-in</th>
                  <th style={{ width: 120 }}></th>
                </tr>
              </thead>
              <tbody>
                {(members ?? []).length === 0 && (
                  <tr><td colSpan={5} className="muted">No members yet. Invite someone to get started.</td></tr>
                )}
                {(members ?? []).map((m) => {
                  return (
                    <tr key={m.admin_id}>
                      <td>
                        <div style={{ fontWeight: 500 }}>{m.name || m.email}</div>
                        {m.name && <div className="muted" style={{ fontSize: 12 }}>{m.email}</div>}
                        {!m.is_active && <span className="tag">deactivated</span>}
                      </td>
                      <td>
                        {m.can_change_role ? (
                          <select
                            value={m.role}
                            onChange={(e) => onRoleChange(m, e.target.value as "admin" | "member")}
                            aria-label={`Role of ${m.email}`}
                          >
                            <option value="admin">Workspace Admin</option>
                            <option value="member">Bot Admin</option>
                          </select>
                        ) : (
                          <span className="tag">{ROLE_LABEL[m.role]}</span>
                        )}
                        {m.admin_id === me?.id && <span className="muted" style={{ fontSize: 12, marginLeft: 6 }}>(you)</span>}
                      </td>
                      <td style={{ fontSize: 13 }}>
                        {m.role !== "member" ? (
                          <span className="muted">All bots</span>
                        ) : (
                          <>
                            {m.bots.map((b) => (
                              <span key={b.slug} className="tag" style={{ marginRight: 4 }}>
                                {b.name}{b.role === "viewer" ? " (view)" : ""}
                              </span>
                            ))}
                            {m.can_edit_bots && (
                              <button className="ghost compact" onClick={() => setEditing(m)}>Edit</button>
                            )}
                          </>
                        )}
                      </td>
                      <td className="muted" style={{ fontSize: 12 }}>
                        {m.last_login_at ? relativeTime(m.last_login_at) : "Never"}
                      </td>
                      <td>
                        {m.can_remove && (
                          <button
                            className="ghost compact"
                            onClick={() => onRemove(m)}
                            aria-label={`Remove ${m.email}`}
                          >
                            <Trash2 size={13} strokeWidth={1.75} />
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table></div>
          </div>

          <h2 style={{ marginTop: 28 }}>Pending invitations</h2>
          <div className="card" style={{ padding: 0 }}>
            <div className="table-scroll"><table className="table">
              <thead>
                <tr>
                  <th>Email</th>
                  <th>Role</th>
                  <th>Invited by</th>
                  <th>Expires</th>
                  <th style={{ width: 140 }}></th>
                </tr>
              </thead>
              <tbody>
                {invites.length === 0 && (
                  <tr><td colSpan={5} className="muted">No pending invitations.</td></tr>
                )}
                {invites.map((inv) => {
                  const manageable = isSuperadmin || inv.role === "bot_admin";
                  return (
                    <tr key={inv.id}>
                      <td>{inv.email}</td>
                      <td style={{ fontSize: 13 }}>
                        {inv.role === "admin" ? "Workspace Admin" : "Bot Admin"}
                        {inv.bots.length > 0 && (
                          <div className="muted" style={{ fontSize: 12 }}>
                            {inv.bots.map((b) => b.name).join(", ")}
                          </div>
                        )}
                      </td>
                      <td className="muted" style={{ fontSize: 12 }}>{inv.invited_by_email ?? "—"}</td>
                      <td className="muted" style={{ fontSize: 12 }}>
                        {inv.expires_at ? new Date(inv.expires_at).toLocaleDateString() : "Never"}
                      </td>
                      <td>
                        <div className="row" style={{ gap: 4 }}>
                          {manageable && (
                            <>
                              <button className="ghost compact" onClick={() => onResend(inv)}
                                      aria-label={`Resend to ${inv.email}`}>
                                <RotateCw size={13} strokeWidth={1.75} />
                              </button>
                              <button className="ghost compact" onClick={() => onRevoke(inv)}
                                      aria-label={`Revoke invite for ${inv.email}`}>
                                <Trash2 size={13} strokeWidth={1.75} />
                              </button>
                            </>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table></div>
          </div>
        </>
      )}

      {workspace && (
        <InviteModal
          open={inviteOpen}
          onClose={() => setInviteOpen(false)}
          workspaceId={workspace.id}
          workspaceName={workspace.name}
          canInviteAdmins={isSuperadmin}
          bots={bots}
          onDone={refresh}
        />
      )}
      {workspace && editing && (
        <EditBotsModal
          member={editing}
          workspaceId={workspace.id}
          bots={bots}
          onClose={() => setEditing(null)}
          onSaved={async () => {
            setEditing(null);
            await refresh();
          }}
        />
      )}
    </AdminShell>
  );
}

function parseEmails(raw: string): string[] {
  return Array.from(
    new Set(
      raw
        .split(/[\s,;]+/)
        .map((s) => s.trim().toLowerCase())
        .filter(Boolean),
    ),
  );
}

function BotChecklist({
  bots,
  selected,
  onChange,
}: {
  bots: Bot[];
  selected: Set<string>;
  onChange: (next: Set<string>) => void;
}) {
  if (bots.length === 0) {
    return <p className="muted" style={{ fontSize: 13 }}>This workspace has no bots yet. Create one first.</p>;
  }
  return (
    <div style={{ maxHeight: 220, overflowY: "auto", border: "1px solid var(--border)", borderRadius: 6, padding: 8 }}>
      {bots.map((b) => (
        <label key={b.slug} className="row" style={{ gap: 8, padding: "4px 0", cursor: "pointer" }}>
          <input
            type="checkbox"
            checked={selected.has(b.slug)}
            onChange={(e) => {
              const next = new Set(selected);
              if (e.target.checked) next.add(b.slug);
              else next.delete(b.slug);
              onChange(next);
            }}
          />
          <span>{b.name}</span>
          <span className="muted" style={{ fontSize: 12, fontFamily: "var(--font-mono)" }}>{b.slug}</span>
        </label>
      ))}
    </div>
  );
}

function InviteModal({
  open,
  onClose,
  workspaceId,
  workspaceName,
  canInviteAdmins,
  bots,
  onDone,
}: {
  open: boolean;
  onClose: () => void;
  workspaceId: string;
  workspaceName: string;
  canInviteAdmins: boolean;
  bots: Bot[];
  onDone: () => void;
}) {
  const [emailsRaw, setEmailsRaw] = useState("");
  const [role, setRole] = useState<InviteRole>("bot_admin");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [results, setResults] = useState<InviteResult[] | null>(null);

  const emails = useMemo(() => parseEmails(emailsRaw), [emailsRaw]);
  const effectiveRole: InviteRole = canInviteAdmins ? role : "bot_admin";
  const needsBots = effectiveRole === "bot_admin";
  const canSubmit = emails.length > 0 && (!needsBots || selected.size > 0) && !submitting;

  function reset() {
    setEmailsRaw("");
    setRole("bot_admin");
    setSelected(new Set());
    setError(null);
    setResults(null);
  }

  async function submit() {
    setSubmitting(true);
    setError(null);
    try {
      const res = await api.inviteToWorkspace(workspaceId, {
        emails,
        role: effectiveRole,
        bots: needsBots ? Array.from(selected).map((slug) => ({ bot: slug, role: "admin" as const })) : [],
      });
      setResults(res.results);
      onDone();
    } catch (err) {
      setError(errorText(err, "Invite failed"));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <Modal
      open={open}
      onClose={() => {
        reset();
        onClose();
      }}
      title={`Invite to ${workspaceName}`}
      size="md"
      closeOnBackdrop={!submitting}
    >
      {results ? (
        <div>
          <ul style={{ paddingLeft: 18 }}>
            {results.map((r) => (
              <li key={r.email} style={{ marginBottom: 4 }}>
                <strong>{r.email}</strong> — {RESULT_LABEL[r.status] ?? r.status}
                {(r.status === "invited" || r.status === "updated") && !r.email_queued && (
                  <div className="muted" style={{ fontSize: 12 }}>
                    The email couldn&apos;t be sent: email isn&apos;t set up on the server. Someone
                    who already has an account can still sign in to see the invitation.
                  </div>
                )}
              </li>
            ))}
          </ul>
          <div className="row" style={{ justifyContent: "flex-end", gap: 8 }}>
            <button className="ghost" onClick={reset}>Invite more</button>
            <button onClick={() => { reset(); onClose(); }}>Done</button>
          </div>
        </div>
      ) : (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            if (canSubmit) submit();
          }}
        >
          <label htmlFor="invite-emails">Email addresses</label>
          <textarea
            id="invite-emails"
            rows={3}
            value={emailsRaw}
            onChange={(e) => setEmailsRaw(e.target.value)}
            placeholder="one@example.org, two@example.org"
            style={{ width: "100%" }}
          />
          <div className="muted" style={{ fontSize: 12 }}>
            Separate with commas, spaces or new lines. {emails.length > 0 && `${emails.length} address${emails.length === 1 ? "" : "es"}.`}
          </div>

          <fieldset style={{ border: "none", padding: 0, marginTop: 16 }}>
            <legend>Role</legend>
            {canInviteAdmins && (
              <label className="row" style={{ gap: 8, cursor: "pointer" }}>
                <input type="radio" name="invite-role" checked={role === "admin"} onChange={() => setRole("admin")} />
                <span><strong>Workspace Admin</strong> — manages every bot and member in this workspace</span>
              </label>
            )}
            <label className="row" style={{ gap: 8, cursor: "pointer" }}>
              <input type="radio" name="invite-role" checked={effectiveRole === "bot_admin"} onChange={() => setRole("bot_admin")} />
              <span><strong>Bot Admin</strong> — configures only the bots you pick</span>
            </label>
          </fieldset>

          {needsBots && (
            <div style={{ marginTop: 12 }}>
              <label>Bots</label>
              <BotChecklist bots={bots} selected={selected} onChange={setSelected} />
            </div>
          )}

          <p className="muted" style={{ fontSize: 12, marginTop: 12 }}>
            <Mail size={12} strokeWidth={1.75} /> Each person gets an email with a link. It opens the sign-in page;
            people without an account can create one there.
          </p>

          {error && <div className="error" role="alert">{error}</div>}
          <div className="row" style={{ justifyContent: "flex-end", gap: 8, marginTop: 12 }}>
            <button type="button" className="ghost" onClick={onClose} disabled={submitting}>Cancel</button>
            <button type="submit" disabled={!canSubmit}>
              {submitting ? "Sending…" : `Send invite${emails.length > 1 ? "s" : ""}`}
            </button>
          </div>
        </form>
      )}
    </Modal>
  );
}

function EditBotsModal({
  member,
  workspaceId,
  bots,
  onClose,
  onSaved,
}: {
  member: WorkspaceMember;
  workspaceId: string;
  bots: Bot[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const [selected, setSelected] = useState<Set<string>>(new Set(member.bots.map((b) => b.slug)));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function save() {
    setSaving(true);
    setError(null);
    try {
      const existing = new Map(member.bots.map((b) => [b.slug, b.role]));
      await api.updateWorkspaceMember(workspaceId, member.admin_id, {
        role: member.role,
        bots: Array.from(selected).map((slug) => ({ bot: slug, role: existing.get(slug) ?? "admin" })),
      });
      onSaved();
    } catch (err) {
      setError(errorText(err, "Save failed"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <Modal open onClose={onClose} title={`Bots for ${member.email}`} size="md" closeOnBackdrop={!saving}>
      <p className="muted" style={{ marginTop: 0, fontSize: 13 }}>
        Bot Admins can configure only these bots.
      </p>
      <BotChecklist bots={bots} selected={selected} onChange={setSelected} />
      {error && <div className="error" role="alert">{error}</div>}
      <div className="row" style={{ justifyContent: "flex-end", gap: 8, marginTop: 12 }}>
        <button className="ghost" onClick={onClose} disabled={saving}>Cancel</button>
        <button onClick={save} disabled={saving || selected.size === 0}>
          {saving ? "Saving…" : "Save"}
        </button>
      </div>
    </Modal>
  );
}
