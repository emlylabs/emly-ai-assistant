// Three skill types replace today's two-checkbox combo
// (`requires_rag` × `skip_slot_filling`) with a name + description picker.
//
// The fourth combination (RAG + slot-filling) maps to "advanced".
//
// `inferType` reads the existing flags so a topic created via the legacy
// editor opens correctly under the new picker. `applyType` mutates the
// flags to match a chosen type.

export type SkillType = "answer_from_knowledge" | "collect_info" | "free_chat" | "support_ticket" | "advanced";

export const SKILL_TYPE_OPTIONS: {
  type: SkillType;
  label: string;
  description: string;
  example: string;
}[] = [
  {
    type: "answer_from_knowledge",
    label: "Answer from knowledge",
    description: "Bot looks up answers in your uploaded files. No questions asked first.",
    example: "Customer support FAQ over a docs site.",
  },
  {
    type: "collect_info",
    label: "Collect information",
    description: "Bot asks the visitor for things you need (name, email, …) before responding.",
    example: "Lead capture: collect name + email + use case, then confirm a callback.",
  },
  {
    type: "free_chat",
    label: "Free conversation",
    description: "Bot just chats based on the prompt you write. No knowledge lookups, no field collection.",
    example: "A greeter that recommends pages on your site.",
  },
  {
    type: "support_ticket",
    label: "Create support ticket",
    description:
      "Your other skills offer a ticket when it fits. If the visitor says yes, the bot asks for their email and files an AI-written ticket in your helpdesk: Closed if the problem was solved, Open if not.",
    example: "Support bot that logs every conversation in Zoho Desk, Zendesk or Freshdesk.",
  },
];

export type SkillTypeFlags = {
  requires_rag: boolean;
  skip_slot_filling: boolean;
};

/** A support-ticket skill's `ticket` block. Defaults mirror services/bot_templates.py. */
export type TicketSettings = {
  helpdesk_providers: string[];
  offer_text: string;
  offer_when: string;
  ticket_prompt: string;
  include_transcript: boolean;
  fallback_email: string;
  confirmation: string;
};

export const DEFAULT_TICKET_PROMPT =
  "Write a support ticket for our support team from this conversation. Subject: one line describing the customer's problem. Description: what the customer needed, the details they gave (product, order number, error message), what the assistant suggested, and whether it worked.";

export function defaultTicketSettings(): TicketSettings {
  return {
    helpdesk_providers: [],
    offer_text: "Would you like me to create a support ticket for this?",
    offer_when:
      "After you have answered a customer's support question or problem, or when you cannot solve it, offer to create a support ticket. Never offer one for greetings, small talk or sales questions.",
    ticket_prompt: DEFAULT_TICKET_PROMPT,
    include_transcript: true,
    fallback_email: "",
    confirmation: "Thanks! I've passed this to our support team. You'll hear back at {email}.",
  };
}

export const TICKET_EMAIL_SLOT = {
  name: "email",
  slot_type: "email",
  required: true,
  description: "the email address the support team should reply to",
  prompt_template: "Sure. What email address should our support team reply to?",
};

export function inferType(flags: Partial<SkillTypeFlags> & { ticket?: boolean }): SkillType {
  if (flags.ticket) return "support_ticket";
  const ragOn = Boolean(flags.requires_rag);
  const slotOn = !flags.skip_slot_filling;
  if (ragOn && slotOn) return "advanced";
  if (ragOn) return "answer_from_knowledge";
  if (slotOn) return "collect_info";
  return "free_chat";
}

export function applyType(type: SkillType): SkillTypeFlags {
  switch (type) {
    case "answer_from_knowledge":
      return { requires_rag: true, skip_slot_filling: true };
    case "collect_info":
      return { requires_rag: false, skip_slot_filling: false };
    case "free_chat":
      return { requires_rag: false, skip_slot_filling: true };
    case "support_ticket":
      // The `ticket` block itself is added by the editor (defaultTicketSettings).
      return { requires_rag: false, skip_slot_filling: false };
    case "advanced":
      return { requires_rag: true, skip_slot_filling: false };
  }
}
