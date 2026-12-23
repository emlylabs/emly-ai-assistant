"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { ChevronRight } from "lucide-react";
import AdminShell from "@/components/AdminShell";
import { AdminListItem, PendingAdmin, api } from "@/lib/api";

/**
 * Users — superadmin-only overview of every account.
 *
 * People join through workspace invitations (Workspaces → Members); this
 * page lists accounts with their workspace roles, lets the superadmin
 * disable/enable them, and revoke outstanding invitations. The superadmin
 * itself is configured (AUTH_BOOTSTRAP_SUPERADMIN_EMAIL), never granted here.
 */
export default function AdminsPage() {
  const [admins, setAdmins] = useState<AdminListItem[]>([]);
  const [pending, setPending] = useState<PendingAdmin[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const list = await api.listAdmins();
      setAdmins(list.admins);
      setPending(list.pending);
    } catch (err: any) {
      setError(err?.message ?? "Failed to load");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  async function onRevoke(email: string) {
    if (!confirm(`Revoke pending invite for ${email}?`)) return;
    try {
      await api.revokePendingAdmin(email);
      await refresh();
    } catch (err: any) {
      setError(err?.message ?? "Failed to revoke");
    }
  }

  async function onSetActive(admin: AdminListItem, value: boolean) {
    try {
      await api.updateAdmin(admin.id, { is_active: value });
      await refresh();
    } catch (err: any) {
      setError(err?.message ?? "Failed to update admin");
    }
  }

  return (
    <AdminShell>
      <div className="header">
        <div>
          <h1>Users</h1>
          <div className="muted" style={{ fontSize: 13, marginTop: 4 }}>
            To add someone, invite them from a workspace&apos;s{" "}
            <Link href="/workspace/members">Members</Link> page.
          </div>
        </div>
      </div>

      {error && <div className="error">{error}</div>}

      <div className="stack">
        <div className="card">
          <h2 style={{ marginTop: 0 }}>Accounts</h2>
          {loading ? (
            <p className="muted">Loading…</p>
          ) : (
            <div className="table-stack"><table>
              <thead>
                <tr>
                  <th>Email</th>
                  <th>Workspaces</th>
                  <th>Bots</th>
                  <th>Status</th>
                  <th>Last sign-in</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {admins.map((u) => (
                  <tr key={u.id}>
                    <td data-label="Email">
                      <Link
                        href={`/admins/${encodeURIComponent(u.id)}`}
                        style={{ color: "inherit", textDecoration: "none" }}
                      >
                        {u.email}
                      </Link>
                    </td>
                    <td data-label="Role">
                      {u.is_superadmin ? (
                        <span className="tag">Superadmin</span>
                      ) : u.workspaces.length === 0 ? (
                        <span className="muted">No workspace</span>
                      ) : (
                        <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
                          {u.workspaces.map((w) => (
                            <span key={w.workspace_id} className="tag muted" title={w.workspace_id}>
                              {w.workspace_name} · {w.role === "admin" ? "Workspace Admin" : "Bot Admin"}
                            </span>
                          ))}
                        </div>
                      )}
                    </td>
                    <td data-label="Bots">
                      <Link
                        href={`/admins/${encodeURIComponent(u.id)}`}
                        className="ghost compact"
                        style={{ display: "inline-flex", alignItems: "center", gap: 4 }}
                      >
                        {(() => {
                          const count = u.memberships?.length ?? 0;
                          if (count === 0) return "Manage…";
                          return `${count} bot${count === 1 ? "" : "s"}`;
                        })()}
                        <ChevronRight size={12} strokeWidth={1.75} />
                      </Link>
                    </td>
                    <td data-label="Status">
                      <span className={u.is_active ? "tag" : "tag muted"}>
                        {u.is_active ? "active" : "disabled"}
                      </span>
                    </td>
                    <td data-label="Last sign-in" className="muted">
                      {u.last_login_at ? new Date(u.last_login_at).toLocaleString() : "never"}
                    </td>
                    <td style={{ textAlign: "right" }}>
                      {!u.is_superadmin && (
                        <button className="ghost" onClick={() => onSetActive(u, !u.is_active)}>
                          {u.is_active ? "Disable" : "Enable"}
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table></div>
          )}
        </div>

        <div className="card">
          <h2 style={{ marginTop: 0 }}>Pending invites</h2>
          {loading ? (
            <p className="muted">Loading…</p>
          ) : pending.length === 0 ? (
            <p className="muted">No pending invites.</p>
          ) : (
            <div className="table-stack"><table>
              <thead>
                <tr>
                  <th>Email</th>
                  <th>Created</th>
                  <th>Bot assignments</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {pending.map((p) => (
                  <tr key={p.id}>
                    <td data-label="Email">
                      {p.email}
                      {p.kind === "workspace_invite" && (
                        <span className="tag muted" style={{ marginLeft: 6 }}>
                          {p.workspace_role === "admin" ? "Workspace Admin" : "Bot Admin"}
                        </span>
                      )}
                    </td>
                    <td data-label="Created" className="muted">{new Date(p.created_at).toLocaleString()}</td>
                    <td data-label="Bot assignments" className="muted">
                      {p.bot_assignments.length === 0
                        ? "—"
                        : p.bot_assignments.map((a) => `${a.role}@${a.bot_id}`).join(", ")}
                    </td>
                    <td style={{ textAlign: "right" }}>
                      <button className="ghost" onClick={() => onRevoke(p.email)}>
                        Revoke
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table></div>
          )}
        </div>
      </div>
    </AdminShell>
  );
}
