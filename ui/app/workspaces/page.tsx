"use client";

/**
 * All workspaces (superadmin): create, rename, delete. Members and
 * invitations are managed per workspace on /workspace/members.
 */
import { useCallback, useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { Plus, Trash2 } from "lucide-react";
import AdminShell from "@/components/AdminShell";
import Modal from "@/components/Modal";
import { Workspace, api } from "@/lib/api";
import { slugify } from "@/lib/slugify";
import { useWorkspace } from "@/lib/workspace";

function codeOf(err: unknown): string | null {
  const d = (err as { detail?: unknown })?.detail;
  return d && typeof d === "object" && "code" in (d as object) ? String((d as { code: string }).code) : null;
}

export default function WorkspacesPage() {
  const router = useRouter();
  const { isSuperadmin, me, select, refresh: refreshMe } = useWorkspace();
  const [rows, setRows] = useState<Workspace[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [name, setName] = useState("");
  const [slug, setSlug] = useState("");
  const [slugTouched, setSlugTouched] = useState(false);
  const [busy, setBusy] = useState(false);

  const refresh = useCallback(async () => {
    setError(null);
    try {
      setRows(await api.listWorkspaces());
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load workspaces");
    }
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  async function onCreate() {
    setBusy(true);
    setError(null);
    try {
      const ws = await api.createWorkspace({ name: name.trim(), slug });
      setCreating(false);
      setName("");
      setSlug("");
      setSlugTouched(false);
      await Promise.all([refresh(), refreshMe()]);
      select(ws.slug);
      router.push("/workspace/members");
    } catch (err) {
      setError(codeOf(err) === "slug_taken" ? "That URL name is taken." : err instanceof Error ? err.message : "Create failed");
    } finally {
      setBusy(false);
    }
  }

  async function onRename(ws: Workspace) {
    const next = window.prompt("New name", ws.name)?.trim();
    if (!next || next === ws.name) return;
    try {
      await api.renameWorkspace(ws.id, next);
      await Promise.all([refresh(), refreshMe()]);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Rename failed");
    }
  }

  async function onDelete(ws: Workspace) {
    if (!confirm(`Delete workspace "${ws.name}"? Pending invitations are revoked and members lose access.`)) return;
    try {
      await api.deleteWorkspace(ws.id);
      await Promise.all([refresh(), refreshMe()]);
    } catch (err) {
      setError(
        codeOf(err) === "workspace_has_bots"
          ? "Delete or move its bots first."
          : err instanceof Error ? err.message : "Delete failed",
      );
    }
  }

  if (me && !isSuperadmin) {
    return (
      <AdminShell>
        <div className="card narrow" style={{ padding: 24 }}>Only the superadmin manages workspaces.</div>
      </AdminShell>
    );
  }

  return (
    <AdminShell>
      <div className="header">
        <div>
          <h1>Workspaces</h1>
          <div className="muted" style={{ fontSize: 13, marginTop: 4 }}>
            Each workspace has its own bots, templates and members.
          </div>
        </div>
        <div className="row">
          <button onClick={() => setCreating(true)}>
            <Plus size={14} strokeWidth={1.75} /> New workspace
          </button>
        </div>
      </div>

      {error && <div className="error" role="alert">{error}</div>}

      {!rows ? (
        <p className="muted">Loading…</p>
      ) : (
        <div className="card" style={{ padding: 0 }}>
          <div className="table-scroll"><table className="table">
            <thead>
              <tr>
                <th>Name</th>
                <th>Bots</th>
                <th>Members</th>
                <th style={{ width: 200 }}></th>
              </tr>
            </thead>
            <tbody>
              {rows.map((ws) => (
                <tr key={ws.id}>
                  <td>
                    <div style={{ fontWeight: 500 }}>{ws.name}</div>
                    <div className="muted" style={{ fontSize: 12, fontFamily: "var(--font-mono)" }}>{ws.slug}</div>
                  </td>
                  <td>{ws.bot_count}</td>
                  <td>{ws.member_count ?? "—"}</td>
                  <td>
                    <div className="row" style={{ gap: 4 }}>
                      <button className="ghost compact" onClick={() => { select(ws.slug); router.push("/bots"); }}>Open</button>
                      <button className="ghost compact" onClick={() => { select(ws.slug); router.push("/workspace/members"); }}>Members</button>
                      <button className="ghost compact" onClick={() => onRename(ws)}>Rename</button>
                      <button className="ghost compact" onClick={() => onDelete(ws)} aria-label={`Delete ${ws.name}`}>
                        <Trash2 size={13} strokeWidth={1.75} />
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table></div>
        </div>
      )}

      <Modal open={creating} onClose={() => setCreating(false)} title="New workspace" size="sm" closeOnBackdrop={!busy}>
        <form onSubmit={(e) => { e.preventDefault(); if (name.trim() && slug.length >= 2) onCreate(); }}>
          <label htmlFor="ws-name">Name</label>
          <input
            id="ws-name"
            value={name}
            onChange={(e) => {
              setName(e.target.value);
              if (!slugTouched) setSlug(slugify(e.target.value));
            }}
            autoFocus
            style={{ width: "100%" }}
          />
          <label htmlFor="ws-slug" style={{ marginTop: 12 }}>URL name</label>
          <input
            id="ws-slug"
            value={slug}
            onChange={(e) => { setSlugTouched(true); setSlug(e.target.value.toLowerCase()); }}
            pattern="[a-z0-9][a-z0-9-]{0,62}[a-z0-9]"
            style={{ width: "100%", fontFamily: "var(--font-mono)" }}
          />
          <div className="row" style={{ justifyContent: "flex-end", gap: 8, marginTop: 16 }}>
            <button type="button" className="ghost" onClick={() => setCreating(false)} disabled={busy}>Cancel</button>
            <button type="submit" disabled={busy || !name.trim() || slug.length < 2}>
              {busy ? "Creating…" : "Create"}
            </button>
          </div>
        </form>
      </Modal>
    </AdminShell>
  );
}
