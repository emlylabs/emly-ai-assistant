"use client";

/**
 * Current-workspace state shared by the shell and the workspace pages.
 *
 * Source of truth, in order: ``?ws=<slug>`` in the URL (shareable links),
 * then localStorage, then the first workspace the admin can open. Changing
 * it fires a window event so every mounted ``useWorkspace`` updates.
 *
 * Roles per workspace come from ``/auth/me``: ``superadmin`` (sees all),
 * ``admin`` (Workspace Admin) or ``member`` (Bot Admin: own bots only).
 */
import { useCallback, useEffect, useState } from "react";
import { AdminUser, WorkspaceSummary, api } from "@/lib/api";

/** Mirrors ``models.workspaces.DEFAULT_WORKSPACE_ID`` (rows from before workspaces). */
export const DEFAULT_WORKSPACE_ID = "ws-default";

const STORAGE_KEY = "emly-current-workspace";
const CHANGE_EVENT = "emly-workspace-change";

let mePromise: Promise<AdminUser> | null = null;

/** One ``/auth/me`` per page load, shared by every caller. */
export function loadMe(force = false): Promise<AdminUser> {
  if (!mePromise || force) {
    mePromise = api.me().catch((err) => {
      mePromise = null;
      throw err;
    });
  }
  return mePromise;
}

function urlWorkspace(): string | null {
  if (typeof window === "undefined") return null;
  try {
    return new URLSearchParams(window.location.search).get("ws");
  } catch {
    return null;
  }
}

export function readStoredWorkspace(): string | null {
  if (typeof window === "undefined") return null;
  try {
    return localStorage.getItem(STORAGE_KEY);
  } catch {
    return null;
  }
}

export function setCurrentWorkspace(slug: string): void {
  try {
    localStorage.setItem(STORAGE_KEY, slug);
  } catch {}
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent(CHANGE_EVENT, { detail: slug }));
  }
}

export function resolveWorkspace(
  me: AdminUser | null,
  preferred: string | null,
): WorkspaceSummary | null {
  const list = me?.workspaces ?? [];
  if (preferred) {
    const hit = list.find((w) => w.slug === preferred || w.id === preferred);
    if (hit) return hit;
  }
  return list[0] ?? null;
}

export type WorkspaceState = {
  me: AdminUser | null;
  workspaces: WorkspaceSummary[];
  workspace: WorkspaceSummary | null;
  isSuperadmin: boolean;
  /** Superadmin or Workspace Admin of the current workspace. */
  isWorkspaceAdmin: boolean;
  select: (slug: string) => void;
  /** Re-fetch ``/auth/me`` (after creating a workspace, accepting an invite…). */
  refresh: () => Promise<void>;
  error: unknown;
};

export function useWorkspace(): WorkspaceState {
  const [me, setMe] = useState<AdminUser | null>(null);
  const [preferred, setPreferred] = useState<string | null>(null);
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    const fromUrl = urlWorkspace();
    if (fromUrl) {
      try {
        localStorage.setItem(STORAGE_KEY, fromUrl);
      } catch {}
    }
    setPreferred(fromUrl ?? readStoredWorkspace());
    let cancelled = false;
    loadMe()
      .then((m) => !cancelled && setMe(m))
      .catch((e) => !cancelled && setError(e));
    const onChange = (e: Event) => setPreferred((e as CustomEvent<string>).detail);
    window.addEventListener(CHANGE_EVENT, onChange);
    return () => {
      cancelled = true;
      window.removeEventListener(CHANGE_EVENT, onChange);
    };
  }, []);

  const workspace = resolveWorkspace(me, preferred);
  const isSuperadmin = Boolean(me?.is_superadmin);

  const select = useCallback((slug: string) => {
    setCurrentWorkspace(slug);
    // Keep a shareable ?ws= in the URL without a navigation.
    try {
      const url = new URL(window.location.href);
      url.searchParams.set("ws", slug);
      window.history.replaceState(window.history.state, "", url.toString());
    } catch {}
  }, []);

  const refresh = useCallback(async () => {
    const m = await loadMe(true);
    setMe(m);
  }, []);

  return {
    me,
    workspaces: me?.workspaces ?? [],
    workspace,
    isSuperadmin,
    isWorkspaceAdmin: isSuperadmin || workspace?.role === "admin",
    select,
    refresh,
    error,
  };
}

export function roleLabel(role: string | null | undefined): string {
  switch (role) {
    case "superadmin":
      return "Superadmin";
    case "admin":
      return "Workspace Admin";
    case "member":
      return "Bot Admin";
    default:
      return "";
  }
}
