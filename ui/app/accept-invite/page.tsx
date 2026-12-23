"use client";

/**
 * /accept-invite — landing page for invitation emails.
 *
 * Two modes:
 *  1. `?token=…` — the user clicked the email link. Signed-out visitors
 *     with a live invitation go straight to the login page (the backend
 *     pre-fills their email, and with the built-in sign-in lets a new
 *     invitee create their account). Coming back from login, the
 *     invitation is accepted automatically when the signed-in email
 *     matches; someone already signed in gets Accept / Decline buttons.
 *  2. No `?token=` — picker mode, reached after login when the account
 *     has pending invitations: one card per invitation.
 */

import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { AdminUser, InviteByToken, MyInvite, api, loginUrl } from "@/lib/api";
import { loadMe, setCurrentWorkspace } from "@/lib/workspace";

type TokenStatus = InviteByToken["status"];

/** Marks "we sent this visitor to login for this token" so the return trip auto-accepts. */
const AUTO_ACCEPT_KEY = "emly-invite-auto-accept";

function terminalMessage(status: TokenStatus): string {
  switch (status) {
    case "accepted":
      return "This invitation has already been accepted.";
    case "rejected":
      return "This invitation has been declined.";
    case "expired":
      return "This invitation has expired. Ask for a new one.";
    case "revoked":
      return "This invitation has been withdrawn.";
    default:
      return "";
  }
}

function roleText(inv: InviteByToken): string {
  if (inv.invite_type === "workspace_admin") return "Workspace Admin";
  return "Bot Admin";
}

function placeText(inv: InviteByToken): string {
  return inv.workspace_name ?? inv.bot_name ?? "a workspace";
}

function InviteDetails({ invite }: { invite: InviteByToken }) {
  const bots = invite.bots?.length
    ? invite.bots
    : invite.bot_slug
    ? [{ slug: invite.bot_slug, name: invite.bot_name ?? invite.bot_slug, role: invite.role as "admin" | "viewer" }]
    : [];
  return (
    <>
      <p>
        <strong>{invite.inviter_name || invite.inviter_email || "An administrator"}</strong>
        {" "}invited <strong>{invite.email}</strong> to <strong>{placeText(invite)}</strong> as{" "}
        <span className="tag">{roleText(invite)}</span>.
      </p>
      {invite.invite_type === "workspace_admin" ? (
        <p className="muted" style={{ fontSize: 14 }}>
          You&apos;ll be able to manage every bot, template and member in this workspace.
        </p>
      ) : bots.length > 0 ? (
        <div className="muted" style={{ fontSize: 14 }}>
          You&apos;ll be able to work on:
          <ul style={{ margin: "6px 0 0", paddingLeft: 20 }}>
            {bots.map((b) => (
              <li key={b.slug}>
                {b.name} {b.role === "viewer" && <span className="muted">(read-only)</span>}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </>
  );
}

async function afterAccept(
  res: { bot_slug: string | null; workspace_slug?: string | null },
  router: ReturnType<typeof useRouter>,
) {
  if (res.workspace_slug) setCurrentWorkspace(res.workspace_slug);
  // Roles changed; drop the cached /auth/me so the shell re-reads them.
  await loadMe(true).catch(() => undefined);
  if (res.bot_slug && !res.workspace_slug) {
    router.replace(`/bots/${encodeURIComponent(res.bot_slug)}/dashboard`);
  } else {
    router.replace("/bots");
  }
}

function TokenMode({ token }: { token: string }) {
  const router = useRouter();
  const [invite, setInvite] = useState<InviteByToken | null>(null);
  const [me, setMe] = useState<AdminUser | null | undefined>(undefined);
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState<"accept" | "reject" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const autoTried = useRef(false);
  const returnTo = `/accept-invite?token=${encodeURIComponent(token)}`;

  const loadInvite = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setInvite(await api.getInviteByToken(token));
    } catch (err: any) {
      setError(err?.status === 404 ? "This invitation link is no longer valid." : err?.message ?? "Failed to load invitation");
    } finally {
      setLoading(false);
    }
  }, [token]);

  useEffect(() => {
    loadInvite();
  }, [loadInvite]);

  useEffect(() => {
    api.me().then(setMe).catch(() => setMe(null));
  }, []);

  const goLogin = useCallback(() => {
    try { sessionStorage.setItem(AUTO_ACCEPT_KEY, token); } catch {}
    window.location.href = loginUrl(returnTo);
  }, [token, returnTo]);

  const notMyEmail = !!(invite && me && invite.email.toLowerCase() !== me.email.toLowerCase());

  const onAccept = useCallback(async () => {
    setSubmitting("accept");
    setError(null);
    try {
      await afterAccept(await api.acceptInvite(token), router);
    } catch (err: any) {
      setError(err?.message ?? "Failed to accept invitation");
      setSubmitting(null);
      loadInvite();
    }
  }, [token, router, loadInvite]);

  // Signed out + live invitation → straight to the login page.
  // Back from login for this token with the right account → accept.
  useEffect(() => {
    if (!invite || me === undefined || invite.status !== "pending") return;
    if (me === null) {
      goLogin();
      return;
    }
    let pendingAuto = false;
    try {
      pendingAuto = sessionStorage.getItem(AUTO_ACCEPT_KEY) === token;
      sessionStorage.removeItem(AUTO_ACCEPT_KEY);
    } catch {}
    if (pendingAuto && !notMyEmail && !autoTried.current) {
      autoTried.current = true;
      onAccept();
    }
  }, [invite, me, notMyEmail, token, goLogin, onAccept]);

  async function onReject() {
    if (!confirm("Decline this invitation? You can ask for another one if you change your mind.")) return;
    setSubmitting("reject");
    setError(null);
    try {
      await api.rejectInvite(token);
      router.replace("/");
    } catch (err: any) {
      setError(err?.message ?? "Failed to decline invitation");
      setSubmitting(null);
      loadInvite();
    }
  }

  async function onSwitchAccount() {
    try {
      const res = await api.logout();
      if (res.provider_logout_url) {
        window.location.href = res.provider_logout_url;
        return;
      }
    } catch {}
    goLogin();
  }

  if (loading || me === undefined || (invite?.status === "pending" && (me === null || submitting === "accept"))) {
    return (
      <div className="center">
        <div className="card narrow">
          <p className="muted">
            {submitting === "accept" ? "Joining…" : me === null ? "Taking you to sign in…" : "Loading invitation…"}
          </p>
          {error && <div className="error">{error}</div>}
        </div>
      </div>
    );
  }

  if (error && !invite) {
    return (
      <div className="center">
        <div className="card narrow">
          <h1 style={{ marginTop: 0 }}>Invitation unavailable</h1>
          <p>{error}</p>
          <Link href="/" className="ghost">Go to your workspace</Link>
        </div>
      </div>
    );
  }

  if (!invite) return null;

  if (invite.status !== "pending") {
    return (
      <div className="center">
        <div className="card narrow">
          <h1 style={{ marginTop: 0 }}>Invitation not active</h1>
          <p>{terminalMessage(invite.status)}</p>
          <Link href="/" className="ghost">Go to your workspace</Link>
        </div>
      </div>
    );
  }

  return (
    <div className="center">
      <div className="card narrow">
        <h1 style={{ marginTop: 0 }}>
          Join <strong>{placeText(invite)}</strong>
        </h1>
        <InviteDetails invite={invite} />
        {error && <div className="error">{error}</div>}
        {notMyEmail && me ? (
          <>
            <p className="error" style={{ marginTop: 16 }}>
              You&apos;re signed in as <strong>{me.email}</strong>, but this
              invitation is for <strong>{invite.email}</strong>.
            </p>
            <div className="row" style={{ gap: 12 }}>
              <button onClick={onSwitchAccount}>Sign in as {invite.email}</button>
              <Link href="/" className="ghost">Back to your workspace</Link>
            </div>
          </>
        ) : (
          <div className="row" style={{ marginTop: 20, gap: 12 }}>
            <button onClick={onAccept} disabled={submitting !== null}>Accept</button>
            <button className="ghost" onClick={onReject} disabled={submitting !== null}>
              {submitting === "reject" ? "Declining…" : "Decline"}
            </button>
          </div>
        )}
      </div>
    </div>
  );
}

function PickerMode() {
  const router = useRouter();
  const [me, setMe] = useState<AdminUser | null>(null);
  const [invites, setInvites] = useState<MyInvite[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busyToken, setBusyToken] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      setMe(await api.me());
      setInvites(await api.listMyInvites());
    } catch (err: any) {
      if (err?.status === 401) {
        window.location.href = loginUrl("/accept-invite");
        return;
      }
      setError(err?.message ?? "Failed to load");
    }
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  async function onAccept(token: string) {
    setBusyToken(token);
    setError(null);
    try {
      await afterAccept(await api.acceptInvite(token), router);
    } catch (err: any) {
      setError(err?.message ?? "Failed to accept");
      setBusyToken(null);
      refresh();
    }
  }

  async function onReject(token: string) {
    setBusyToken(token);
    setError(null);
    try {
      await api.rejectInvite(token);
      await refresh();
    } catch (err: any) {
      setError(err?.message ?? "Failed to decline");
    } finally {
      setBusyToken(null);
    }
  }

  if (!me || invites === null) {
    return (
      <div className="center">
        <div className="card narrow">
          <p className="muted">Loading invitations…</p>
          {error && <div className="error">{error}</div>}
        </div>
      </div>
    );
  }

  return (
    <div className="center">
      <div className="card" style={{ maxWidth: 640 }}>
        <h1 style={{ marginTop: 0 }}>Your invitations</h1>
        <p className="muted">
          Accept the ones you want to join. You can come back to the rest later
          from Profile → My invites.
        </p>
        {error && <div className="error">{error}</div>}

        <div className="stack" style={{ marginTop: 16 }}>
          {invites.map((inv) => (
            <div
              key={inv.token}
              className="card"
              style={{ display: "flex", gap: 12, alignItems: "center", justifyContent: "space-between" }}
            >
              <div>
                <div style={{ fontWeight: 600 }}>{placeText(inv)}</div>
                <div className="muted" style={{ fontSize: 14 }}>
                  Invited by {inv.inviter_name || inv.inviter_email || "an administrator"} as{" "}
                  <span className="tag">{roleText(inv)}</span>
                  {inv.invite_type !== "workspace_admin" && inv.bots?.length > 0 && (
                    <> · {inv.bots.map((b) => b.name).join(", ")}</>
                  )}
                </div>
              </div>
              <div className="row" style={{ gap: 6 }}>
                <button onClick={() => onAccept(inv.token)} disabled={busyToken !== null}>
                  {busyToken === inv.token ? "…" : "Accept"}
                </button>
                <button className="ghost" onClick={() => onReject(inv.token)} disabled={busyToken !== null}>
                  Decline
                </button>
              </div>
            </div>
          ))}
          {invites.length === 0 && (
            <p className="muted">You don&apos;t have any pending invitations right now.</p>
          )}
        </div>

        <div className="row" style={{ justifyContent: "flex-end", marginTop: 16 }}>
          <Link href="/bots" className="ghost">Skip for now</Link>
        </div>
      </div>
    </div>
  );
}

function Inner() {
  const params = useSearchParams();
  const token = params.get("token");
  return token ? <TokenMode token={token} /> : <PickerMode />;
}

export default function AcceptInvitePage() {
  return (
    <Suspense
      fallback={
        <div className="center">
          <p className="muted">Loading…</p>
        </div>
      }
    >
      <Inner />
    </Suspense>
  );
}
