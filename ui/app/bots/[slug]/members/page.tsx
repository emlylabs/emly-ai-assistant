"use client";

/**
 * Bot members: who can configure this bot.
 *
 * Workspace Admins of the bot's workspace (and the superadmin) manage
 * this list. Workspace Admins appear as read-only "inherited" rows: their
 * access comes from the workspace and is managed on its Members page.
 * Bot-level grants are ``admin`` (edit) or ``viewer`` (read-only); the
 * per-bot ``owner`` role is retired.
 */
import { FormEvent, useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { useBot } from "@/components/BotShell";
import Modal from "@/components/Modal";
import {
  ApiError,
  GrantableRole,
  Membership,
  OutgoingInvite,
  WorkspaceMember,
  api,
} from "@/lib/api";
import { DEFAULT_WORKSPACE_ID } from "@/lib/workspace";

const ROLES: GrantableRole[] = ["admin", "viewer"];
const ROLE_LABEL: Record<string, string> = {
  superadmin: "Superadmin",
  owner: "Workspace Admin",
  admin: "Bot Admin",
  viewer: "Viewer",
};

function errorCode(err: unknown): string | null {
  const d = (err as { detail?: unknown })?.detail;
  return d && typeof d === "object" && "code" in (d as object) ? String((d as { code: string }).code) : null;
}

const selectStyle = {
  padding: "4px 8px",
  background: "var(--paper)",
  color: "var(--text)",
  border: "1px solid var(--panel-border)",
  borderRadius: 6,
};

export default function BotMembersPage() {
  const { bot, currentRole } = useBot();
  const slug = bot.slug;
  const workspaceId = bot.workspace_id ?? DEFAULT_WORKSPACE_ID;
  // ``owner`` here means Workspace Admin (or superadmin) of this bot's workspace.
  const canManage = currentRole === "owner";

  const [members, setMembers] = useState<Membership[] | null>(null);
  const [workspaceMembers, setWorkspaceMembers] = useState<WorkspaceMember[]>([]);
  const [pendingInvites, setPendingInvites] = useState<OutgoingInvite[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [grantOpen, setGrantOpen] = useState(false);
  const [grantAdminId, setGrantAdminId] = useState("");
  const [grantRole, setGrantRole] = useState<GrantableRole>("admin");
  const [submitting, setSubmitting] = useState(false);
  const [inlineError, setInlineError] = useState<{ adminId: string; msg: string } | null>(null);
  const [inviteOpen, setInviteOpen] = useState(false);
  const [inviteEmail, setInviteEmail] = useState("");
  const [inviteRole, setInviteRole] = useState<GrantableRole>("admin");
  const [inviteSubmitting, setInviteSubmitting] = useState(false);
  const [inviteResult, setInviteResult] = useState<string | null>(null);
  const [inviteError, setInviteError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      setMembers(await api.listBotAdmins(slug));
      setError(null);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to load members");
    }
  }, [slug]);

  const refreshInvites = useCallback(async () => {
    if (!canManage) {
      setPendingInvites([]);  // only Workspace Admins see outgoing invitations
      return;
    }
    try {
      setPendingInvites(await api.listInvitesForBot(slug));
    } catch {
      setPendingInvites([]);
    }
  }, [slug, canManage]);

  useEffect(() => {
    refresh();
    refreshInvites();
  }, [refresh, refreshInvites]);

  // Grant candidates: Bot Admins already in this workspace. Outsiders
  // join through an invitation instead.
  useEffect(() => {
    if (!canManage) return;
    api
      .listWorkspaceMembers(workspaceId)
      .then((res) => setWorkspaceMembers(res.members))
      .catch(() => setWorkspaceMembers([]));
  }, [canManage, workspaceId]);

  const grantable = useMemo(() => {
    const onBot = new Set(members?.map((m) => m.admin_id) ?? []);
    return workspaceMembers.filter((m) => m.role === "member" && m.is_active && !onBot.has(m.admin_id));
  }, [workspaceMembers, members]);

  const emailOf = useCallback(
    (m: Membership) =>
      // Emails are only sent to people who manage the list.
      m.email ?? workspaceMembers.find((w) => w.admin_id === m.admin_id)?.email ?? "Member",
    [workspaceMembers],
  );

  async function onSendInvite(e: FormEvent) {
    e.preventDefault();
    setInviteSubmitting(true);
    setInviteError(null);
    setInviteResult(null);
    try {
      const res = await api.createSpaceInvite({ email: inviteEmail, bot_slug: slug, role: inviteRole });
      setInviteResult(
        res.email_queued
          ? `Invitation sent to ${inviteEmail}.`
          : `Invitation created for ${inviteEmail}, but the email couldn't be sent: email isn't set up on the server.`,
      );
      setInviteEmail("");
      setInviteRole("admin");
      await refreshInvites();
    } catch (err: unknown) {
      const code = errorCode(err);
      setInviteError(
        code === "already_member"
          ? "That person is already in this workspace. Use Add member instead."
          : code === "is_superadmin"
          ? "That's the superadmin, who already has access to everything."
          : code === "invite_already_pending"
          ? "The superadmin has already invited them as Workspace Admin."
          : err instanceof Error
          ? err.message
          : "Failed to send invitation",
      );
    } finally {
      setInviteSubmitting(false);
    }
  }

  async function onRevokeInvite(inviteId: string) {
    if (!confirm("Revoke this pending invitation?")) return;
    try {
      await api.revokeInvite(inviteId);
      await refreshInvites();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to revoke");
    }
  }

  async function onGrant() {
    if (!grantAdminId) return;
    setSubmitting(true);
    try {
      await api.grantMembership(slug, { admin_id: grantAdminId, role: grantRole });
      setGrantOpen(false);
      setGrantAdminId("");
      setGrantRole("admin");
      await refresh();
    } catch (err: unknown) {
      const code = errorCode(err);
      setError(
        code === "not_workspace_member"
          ? "That person isn't in this workspace. Invite them instead."
          : err instanceof ApiError && err.status === 409
          ? "That person already has access to this bot."
          : err instanceof Error
          ? err.message
          : "Grant failed",
      );
    } finally {
      setSubmitting(false);
    }
  }

  async function onRoleChange(adminId: string, role: GrantableRole) {
    setInlineError(null);
    try {
      await api.updateMembershipRole(slug, adminId, { role });
      await refresh();
    } catch (err: unknown) {
      setInlineError({ adminId, msg: err instanceof Error ? err.message : "Update failed" });
      await refresh();
    }
  }

  async function onRevoke(adminId: string) {
    if (!confirm("Remove this person's access to the bot?")) return;
    setInlineError(null);
    try {
      await api.revokeMembership(slug, adminId);
      await refresh();
    } catch (err: unknown) {
      setInlineError({ adminId, msg: err instanceof Error ? err.message : "Revoke failed" });
    }
  }

  return (
    <>
      <div className="header">
        <h1>Members — {bot.name}</h1>
        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          <button className="ghost" onClick={() => { refresh(); refreshInvites(); }}>
            Refresh
          </button>
          {canManage && (
            <button onClick={() => setGrantOpen(true)}>Add member</button>
          )}
          {canManage && (
            <button onClick={() => setInviteOpen(true)} title="Invite someone new to this workspace as a Bot Admin of this bot.">
              Invite by email
            </button>
          )}
        </div>
      </div>

      {!canManage && (
        <div className="banner advisory">
          You can view this list. Only Workspace Admins can add, remove or change access.
        </div>
      )}

      {error && <div className="error">{error}</div>}

      {members === null ? (
        <p className="muted">Loading…</p>
      ) : members.length === 0 ? (
        <p className="muted">No members yet.</p>
      ) : (
        <div className="table-stack"><table>
          <thead>
            <tr>
              <th>Email</th>
              <th>Role</th>
              <th>Added</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {members.map((m) => {
              const inherited = !!m.inherited;
              const isSuper = m.role === "superadmin";
              const showInline = inlineError?.adminId === m.admin_id;
              return (
                <tr key={m.admin_id}>
                  <td data-label="Email">
                    {emailOf(m)}
                    {m.name && <div className="muted" style={{ fontSize: 12 }}>{m.name}</div>}
                  </td>
                  <td data-label="Role">
                    {canManage && !inherited ? (
                      <select
                        value={m.role === "viewer" ? "viewer" : "admin"}
                        onChange={(e) => onRoleChange(m.admin_id, e.target.value as GrantableRole)}
                        style={selectStyle}
                      >
                        {ROLES.map((r) => (
                          <option key={r} value={r}>{ROLE_LABEL[r]}</option>
                        ))}
                      </select>
                    ) : (
                      <span
                        className="tag"
                        title={isSuper ? "Has access to every bot" : inherited ? "Access comes from the workspace" : undefined}
                      >
                        {ROLE_LABEL[m.role] ?? m.role}
                      </span>
                    )}
                  </td>
                  <td data-label="Added" className="muted" style={{ whiteSpace: "nowrap" }}>
                    {isSuper ? "all bots" : inherited ? "via workspace" : new Date(m.created_at).toLocaleString()}
                  </td>
                  <td style={{ textAlign: "right" }}>
                    {canManage && !inherited && (
                      <button className="ghost" onClick={() => onRevoke(m.admin_id)}>
                        Remove
                      </button>
                    )}
                    {canManage && inherited && !isSuper && (
                      <Link className="ghost compact" href="/workspace/members">Manage in workspace</Link>
                    )}
                    {showInline && inlineError && (
                      <div className="error" style={{ marginTop: 6, fontSize: 12 }}>{inlineError.msg}</div>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table></div>
      )}

      {pendingInvites !== null && pendingInvites.length > 0 && (
        <div className="card" style={{ marginTop: 16 }}>
          <h2 style={{ marginTop: 0 }}>Pending invitations</h2>
          <div className="table-stack">
            <table>
              <thead>
                <tr>
                  <th>Email</th>
                  <th>Role</th>
                  <th>Sent</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {pendingInvites.map((inv) => (
                  <tr key={inv.id}>
                    <td data-label="Email">{inv.email}</td>
                    <td data-label="Role">
                      <span className="tag">
                        {inv.invite_type === "workspace_admin" ? "Workspace Admin" : ROLE_LABEL[inv.role] ?? inv.role}
                      </span>
                    </td>
                    <td data-label="Sent" className="muted" style={{ whiteSpace: "nowrap" }}>
                      {new Date(inv.created_at).toLocaleString()}
                    </td>
                    <td style={{ textAlign: "right" }}>
                      {canManage && (
                        <button className="ghost" onClick={() => onRevokeInvite(inv.id)}>Revoke</button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      <Modal
        open={inviteOpen}
        onClose={() => { setInviteOpen(false); setInviteResult(null); setInviteError(null); }}
        title="Invite by email"
        size="sm"
      >
        <form onSubmit={onSendInvite}>
          <div className="modal-body">
            <p className="muted" style={{ marginTop: 0, fontSize: 13 }}>
              The recipient gets an email, signs in, and joins this workspace as a
              Bot Admin of this bot. To give access to several bots at once, invite
              from the workspace&apos;s <Link href="/workspace/members">Members</Link> page.
            </p>
            <div className="field">
              <label htmlFor="invite-by-email">Email</label>
              <input
                id="invite-by-email"
                type="email"
                required
                placeholder="someone@example.com"
                value={inviteEmail}
                onChange={(e) => setInviteEmail(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="invite-by-role">Access</label>
              <select
                id="invite-by-role"
                value={inviteRole}
                onChange={(e) => setInviteRole(e.target.value as GrantableRole)}
              >
                <option value="admin">Bot Admin — can edit</option>
                <option value="viewer">Viewer — read-only</option>
              </select>
            </div>
            {inviteError && <div className="error">{inviteError}</div>}
            {inviteResult && <div className="success">{inviteResult}</div>}
          </div>
          <div className="modal-footer">
            <button
              type="button"
              className="ghost"
              onClick={() => { setInviteOpen(false); setInviteResult(null); setInviteError(null); }}
            >
              Close
            </button>
            <button type="submit" disabled={inviteSubmitting || !inviteEmail}>
              {inviteSubmitting ? "Sending…" : "Send invitation"}
            </button>
          </div>
        </form>
      </Modal>

      <Modal open={grantOpen} onClose={() => setGrantOpen(false)} title="Add member" size="sm">
        <div className="modal-body">
          {grantable.length === 0 ? (
            <p className="muted">
              Everyone in this workspace already has access to this bot. Use
              Invite by email to add someone new.
            </p>
          ) : (
            <>
              <div className="field">
                <label htmlFor="grant-admin">Workspace member</label>
                <select id="grant-admin" value={grantAdminId} onChange={(e) => setGrantAdminId(e.target.value)}>
                  <option value="">— pick a person —</option>
                  {grantable.map((a) => (
                    <option key={a.admin_id} value={a.admin_id}>{a.email}</option>
                  ))}
                </select>
              </div>
              <div className="field">
                <label htmlFor="grant-role">Access</label>
                <select id="grant-role" value={grantRole} onChange={(e) => setGrantRole(e.target.value as GrantableRole)}>
                  {ROLES.map((r) => (
                    <option key={r} value={r}>{ROLE_LABEL[r]}</option>
                  ))}
                </select>
              </div>
            </>
          )}
        </div>
        <div className="modal-footer">
          <button className="ghost" onClick={() => setGrantOpen(false)}>Cancel</button>
          <button onClick={onGrant} disabled={!grantAdminId || submitting}>
            {submitting ? "Granting…" : "Grant"}
          </button>
        </div>
      </Modal>
    </>
  );
}
