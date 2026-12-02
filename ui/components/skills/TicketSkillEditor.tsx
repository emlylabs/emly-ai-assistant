"use client";

import { useEffect, useState } from "react";
import { useBot } from "@/components/BotShell";
import { HelpdeskConnection, api } from "@/lib/api";
import {
  DEFAULT_TICKET_PROMPT,
  TICKET_EMAIL_SLOT,
  TicketSettings,
  defaultTicketSettings,
} from "@/lib/skill-types";

// Settings for the "Create support ticket" skill. How it works for the
// visitor: another skill answers and, when it fits, ends with the offer
// sentence; a "yes" (or "create a ticket") starts this skill, which asks for
// an email unless it's known, then files an AI-written ticket in the picked
// helpdesks: Closed if the customer was satisfied, Open otherwise.

const HELPDESK_NAMES: Record<string, string> = {
  zendesk: "Zendesk",
  freshdesk: "Freshdesk",
  zoho_desk: "Zoho Desk",
};
const EMAIL_RE = /^[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+$/;

type Topic = Record<string, any>;

type Props = {
  topic: Topic;
  onChange: (fn: (t: Topic) => Topic) => void;
  writable: boolean;
};

export default function TicketSkillEditor({ topic, onChange, writable }: Props) {
  const { bot } = useBot();
  const [connections, setConnections] = useState<HelpdeskConnection[] | null>(null);
  const settings: TicketSettings = { ...defaultTicketSettings(), ...(topic.ticket ?? {}) };
  const slots: Record<string, any>[] = Array.isArray(topic.slots) ? topic.slots : [];
  const emailSlot = slots.find((s) => s?.name === "email") ?? TICKET_EMAIL_SLOT;

  useEffect(() => {
    let cancelled = false;
    api
      .listHelpdeskConnections(bot.slug)
      .then((rows) => !cancelled && setConnections(rows))
      .catch(() => !cancelled && setConnections(null));
    return () => {
      cancelled = true;
    };
  }, [bot.slug]);

  function set<K extends keyof TicketSettings>(key: K, value: TicketSettings[K]) {
    onChange((t) => ({ ...t, ticket: { ...defaultTicketSettings(), ...(t.ticket ?? {}), [key]: value } }));
  }

  function setEmailQuestion(question: string) {
    onChange((t) => {
      const current: Record<string, any>[] = Array.isArray(t.slots) ? t.slots : [];
      const others = current.filter((s) => s?.name !== "email");
      const email = { ...TICKET_EMAIL_SLOT, ...(current.find((s) => s?.name === "email") ?? {}) };
      return { ...t, slots: [{ ...email, prompt_template: question }, ...others] };
    });
  }

  function toggleHelpdesk(provider: string, on: boolean) {
    const rest = settings.helpdesk_providers.filter((p) => p !== provider);
    set("helpdesk_providers", on ? [...rest, provider] : rest);
  }

  const rows = connections ?? [];
  const shown = [
    ...rows.map((c) => c.provider),
    ...settings.helpdesk_providers.filter((p) => !rows.some((c) => c.provider === p)),
  ];
  const fallbackBad = settings.fallback_email.trim() !== "" && !EMAIL_RE.test(settings.fallback_email.trim());

  return (
    <div style={{ display: "grid", gap: 16 }}>
      <div className="field" style={{ marginBottom: 0 }}>
        <label>Create tickets in</label>
        {connections === null ? (
          <div className="muted" style={{ fontSize: 12 }}>Couldn&apos;t load this bot&apos;s helpdesk connections.</div>
        ) : shown.length === 0 ? (
          <div className="muted" style={{ fontSize: 12 }}>
            No helpdesk is set up. <a href={`/bots/${bot.slug}/helpdesk`}>Connect Zendesk, Freshdesk or Zoho Desk</a>{" "}
            first.
          </div>
        ) : (
          <div style={{ display: "grid", gap: 6 }}>
            {shown.map((provider) => {
              const row = rows.find((c) => c.provider === provider);
              return (
                <label key={provider} style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 13, fontWeight: 400 }}>
                  <input
                    type="checkbox"
                    checked={settings.helpdesk_providers.includes(provider)}
                    onChange={(e) => toggleHelpdesk(provider, e.target.checked)}
                    disabled={!writable}
                  />
                  {HELPDESK_NAMES[provider] ?? provider}
                  {!row?.ready && (
                    <span className="muted" style={{ fontSize: 11 }}>
                      (not ready, so no ticket is created)
                    </span>
                  )}
                </label>
              );
            })}
          </div>
        )}
      </div>

      <div className="field" style={{ marginBottom: 0 }}>
        <label htmlFor="ticket-offer">Offer sentence</label>
        <input
          id="ticket-offer"
          type="text"
          value={settings.offer_text}
          onChange={(e) => set("offer_text", e.target.value)}
          disabled={!writable}
        />
        <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>
          Your answering skills end their reply with this exact sentence when they offer a ticket. A &quot;yes&quot; to
          it starts this skill. Visitors can also just ask (&quot;create a ticket&quot;, &quot;talk to a human&quot;).
        </div>
      </div>

      <div className="field" style={{ marginBottom: 0 }}>
        <label htmlFor="ticket-when">When to offer a ticket</label>
        <textarea
          id="ticket-when"
          rows={3}
          value={settings.offer_when}
          onChange={(e) => set("offer_when", e.target.value)}
          disabled={!writable}
        />
        <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>
          Added to your answering skills&apos; instructions. The bot never creates a ticket without a yes.
        </div>
      </div>

      <div className="field" style={{ marginBottom: 0 }}>
        <label htmlFor="ticket-email-q">Email question</label>
        <input
          id="ticket-email-q"
          type="text"
          value={emailSlot.prompt_template ?? ""}
          onChange={(e) => setEmailQuestion(e.target.value)}
          disabled={!writable}
        />
        <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>
          Asked only when the visitor&apos;s email isn&apos;t known yet (from their profile or earlier in the chat).
        </div>
      </div>

      <div className="field" style={{ marginBottom: 0 }}>
        <label htmlFor="ticket-prompt">What the ticket should contain</label>
        <textarea
          id="ticket-prompt"
          rows={6}
          value={settings.ticket_prompt}
          onChange={(e) => set("ticket_prompt", e.target.value)}
          disabled={!writable}
        />
        <div className="row" style={{ justifyContent: "space-between", alignItems: "flex-start", gap: 8, marginTop: 4 }}>
          <div className="muted" style={{ fontSize: 12 }}>
            Instructions for the AI that writes the ticket from the whole conversation. It also decides the status:
            Closed when the customer said the problem is solved, Open otherwise.
          </div>
          {settings.ticket_prompt !== DEFAULT_TICKET_PROMPT && (
            <button
              type="button"
              className="ghost"
              style={{ padding: "2px 8px", fontSize: 12, whiteSpace: "nowrap" }}
              onClick={() => set("ticket_prompt", DEFAULT_TICKET_PROMPT)}
              disabled={!writable}
            >
              Reset to default
            </button>
          )}
        </div>
      </div>

      <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 13, fontWeight: 400 }}>
        <input
          type="checkbox"
          checked={settings.include_transcript}
          onChange={(e) => set("include_transcript", e.target.checked)}
          disabled={!writable}
        />
        Add the full conversation transcript below the summary
      </label>

      <div className="field" style={{ marginBottom: 0 }}>
        <label htmlFor="ticket-fallback">Fallback requester email</label>
        <input
          id="ticket-fallback"
          type="email"
          placeholder="chatbot@yourcompany.com"
          value={settings.fallback_email}
          onChange={(e) => set("fallback_email", e.target.value)}
          disabled={!writable}
        />
        <div className={fallbackBad ? "error" : "muted"} style={{ fontSize: 12, marginTop: 4 }}>
          {fallbackBad
            ? "That isn't a valid email address."
            : "Used when the visitor won't share an email; the ticket says \"Anonymous website visitor\". Leave empty to create no ticket in that case."}
        </div>
      </div>

      <div className="field" style={{ marginBottom: 0 }}>
        <label htmlFor="ticket-confirmation">Confirmation message</label>
        <input
          id="ticket-confirmation"
          type="text"
          value={settings.confirmation}
          onChange={(e) => set("confirmation", e.target.value)}
          disabled={!writable}
        />
        <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>
          What the bot says once the ticket is on its way. {"{email}"} is replaced with the visitor&apos;s email.
        </div>
      </div>
    </div>
  );
}
