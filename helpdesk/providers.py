"""Zendesk, Freshdesk and Zoho Desk facts: hosts, credential fields, setup guides.

Each helpdesk is one ``ProviderDescriptor``. The admin API, the admin page
and the data-recipient list all read descriptors instead of branching on
provider names, so a new helpdesk is one more descriptor.

Hosts are built from a typed subdomain (Zendesk, Freshdesk) or picked from
a data-center allowlist (Zoho Desk). Nothing an admin types can point an
API token at another host.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urlsplit

from integrations.common.hosts import public_base_configured, public_base_url, subdomain_origin
from integrations.common.selection import select_known
from integrations.common.zoho import ZOHO_DATA_CENTERS

ZENDESK = "zendesk"
FRESHDESK = "freshdesk"
ZOHO_DESK = "zoho_desk"

API_TOKEN = "api_token"
OAUTH = "oauth"

# Every ticket Emly opens carries this tag so agents can filter for them.
TICKET_TAG = "emly"

ZENDESK_SUFFIX = ".zendesk.com"
FRESHDESK_SUFFIX = ".freshdesk.com"

ZOHO_DESK_SCOPES = (
    "Desk.tickets.READ",
    "Desk.tickets.CREATE",
    "Desk.tickets.UPDATE",
    "Desk.contacts.READ",
    "Desk.contacts.CREATE",
    "Desk.basic.READ",
)

# Zoho Desk API host per Zoho data center (same ids as the accounts servers).
ZOHO_DESK_HOSTS = {
    "us": "https://desk.zoho.com",
    "eu": "https://desk.zoho.eu",
    "in": "https://desk.zoho.in",
    "au": "https://desk.zoho.com.au",
    "jp": "https://desk.zoho.jp",
    "ca": "https://desk.zohocloud.ca",
    "sa": "https://desk.zoho.sa",
    "cn": "https://desk.zoho.com.cn",
}
_ZOHO_DESK_HOSTNAMES = {urlsplit(origin).hostname: origin for origin in ZOHO_DESK_HOSTS.values()}


@dataclass(frozen=True)
class CredentialField:
    """One input on the admin page. ``secret`` inputs are never sent back."""

    key: str
    label: str
    kind: str = "text"  # text | secret | email | select
    required: bool = True
    placeholder: str = ""
    help: str = ""
    options: tuple = ()  # ((value, label), ...) for ``select``

    def to_public(self) -> dict:
        out = {
            "key": self.key,
            "label": self.label,
            "kind": self.kind,
            "required": self.required,
            "placeholder": self.placeholder,
            "help": self.help,
        }
        if self.options:
            out["options"] = [{"value": value, "label": label} for value, label in self.options]
        return out


@dataclass(frozen=True)
class ProviderDescriptor:
    id: str
    name: str
    auth_type: str
    fields: tuple
    steps: tuple = ()
    requirements: tuple = ()
    scopes: tuple = ()
    recipient_detail: str = ""
    # The API origin a stored connection talks to (raises ValueError when unset or invalid).
    origin_of: Optional[Callable[[object], str]] = None
    extra: dict = field(default_factory=dict)

    def to_public(self) -> dict:
        out = {
            "id": self.id,
            "name": self.name,
            "auth_type": self.auth_type,
            "fields": [f.to_public() for f in self.fields],
            "steps": list(self.steps),
            "requirements": list(self.requirements),
            "scopes": list(self.scopes),
        }
        if self.auth_type == OAUTH:
            out["redirect_url"] = oauth_redirect_uri(self.id)
            if urlsplit(out["redirect_url"]).scheme != "https":
                out["requirements"].append(
                    "Set PUBLIC_BASE_URL to the public https origin before connecting."
                )
        out.update(self.extra)
        return out


# --- hosts ---------------------------------------------------------------


def zendesk_origin(subdomain: str) -> str:
    return subdomain_origin((subdomain or "").strip().lower(), ZENDESK_SUFFIX)


def freshdesk_origin(subdomain: str) -> str:
    return subdomain_origin((subdomain or "").strip().lower(), FRESHDESK_SUFFIX)


def zoho_desk_origin(data_center: str) -> str:
    try:
        return ZOHO_DESK_HOSTS[(data_center or "").strip().lower()]
    except KeyError:
        raise ValueError("unknown Zoho data center") from None


def allow_zoho_desk_origin(url: str) -> str:
    """The canonical Zoho Desk origin for a stored URL, or ValueError."""
    parsed = urlsplit((url or "").strip())
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or host not in _ZOHO_DESK_HOSTNAMES
    ):
        raise ValueError("host is not a Zoho Desk host")
    return _ZOHO_DESK_HOSTNAMES[host]


def normalize_subdomain(value: str, suffix: str) -> str:
    """Accept ``acme``, ``acme.zendesk.com`` or ``https://acme.zendesk.com/``; return ``acme``.

    Admins paste the full URL as often as the label. Anything that is not
    exactly one label under ``suffix`` is refused.
    """
    text = (value or "").strip().lower()
    if "://" in text:
        parsed = urlsplit(text)
        if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port or parsed.query or parsed.fragment:
            raise ValueError("subdomain is not valid. Use only the part before " + suffix)
        if parsed.path not in ("", "/"):
            raise ValueError("subdomain is not valid. Use only the part before " + suffix)
        text = parsed.hostname or ""
    if text.endswith(suffix):
        text = text[: -len(suffix)]
    subdomain_origin(text, suffix)  # validates
    return text


# --- descriptors ---------------------------------------------------------

_ZENDESK = ProviderDescriptor(
    id=ZENDESK,
    name="Zendesk",
    auth_type=API_TOKEN,
    fields=(
        CredentialField("subdomain", "Zendesk subdomain", placeholder="acme",
                        help="The part before .zendesk.com in your Zendesk address."),
        CredentialField("account_email", "Agent email", kind="email", placeholder="support@acme.com",
                        help="An agent or admin. Tickets are created through this account."),
        CredentialField("api_token", "API token", kind="secret",
                        help="Admin Center > Apps and integrations > APIs > Zendesk API > Add API token."),
    ),
    requirements=(
        "Token access must be turned on under Admin Center > Apps and integrations > APIs > Zendesk API.",
        "The agent email must belong to an agent or admin, not an end user.",
    ),
    steps=(
        "In Zendesk Admin Center, open Apps and integrations > APIs > Zendesk API and turn on Token access.",
        "Click Add API token, name it (e.g. Emly), and copy the token. Zendesk shows it once.",
        "Enter your subdomain, the email of the agent the token belongs to, and the token, then Save. Emly checks them straight away.",
        "On each form that should open tickets, choose Zendesk under Helpdesk.",
        "Each submission opens a ticket for the visitor, tagged 'emly', with the form fields, recent conversation and a link back to it. A new submission while that ticket is open adds a private note instead.",
    ),
    origin_of=lambda row: zendesk_origin(row.subdomain),
    recipient_detail="When a linked form is submitted, the visitor's name, email, phone, the form fields and recent conversation are sent as a ticket.",
)

_FRESHDESK = ProviderDescriptor(
    id=FRESHDESK,
    name="Freshdesk",
    auth_type=API_TOKEN,
    fields=(
        CredentialField("subdomain", "Freshdesk subdomain", placeholder="acme",
                        help="The part before .freshdesk.com in your helpdesk address."),
        CredentialField("api_token", "API key", kind="secret",
                        help="Profile picture > Profile settings > View API key."),
    ),
    requirements=(
        "The API key belongs to one agent. Tickets are created through that agent's account.",
    ),
    steps=(
        "Sign in to Freshdesk as the agent Emly should act as. Open your profile picture > Profile settings and copy the API key.",
        "Enter your subdomain and the API key, then Save. Emly checks them straight away.",
        "On each form that should open tickets, choose Freshdesk under Helpdesk.",
        "Each submission opens an Open ticket for the visitor, tagged 'emly', with source Chat. A new submission while that ticket is still Open or Pending adds a private note instead.",
    ),
    origin_of=lambda row: freshdesk_origin(row.subdomain),
    recipient_detail="When a linked form is submitted, the visitor's name, email, phone, the form fields and recent conversation are sent as a ticket.",
)

_ZOHO_DESK = ProviderDescriptor(
    id=ZOHO_DESK,
    name="Zoho Desk",
    auth_type=OAUTH,
    fields=(
        CredentialField("data_center", "Data center", kind="select",
                        options=tuple((dc_id, label) for dc_id, label, _host in ZOHO_DATA_CENTERS),
                        help="Where your Zoho Desk account lives. The client secret only works there."),
        CredentialField("client_id", "Client ID"),
        CredentialField("client_secret", "Client secret", kind="secret"),
    ),
    scopes=ZOHO_DESK_SCOPES,
    requirements=(
        "Create a Server-based Application in the same data center as your Zoho Desk account.",
        "The redirect URL registered in Zoho must match the one on this page exactly.",
    ),
    steps=(
        "Open https://api-console.zoho.com/ and create a Server-based Application (or reuse the one you made for Zoho CRM).",
        "Under Authorized Redirect URIs, add the redirect URL shown here. Zoho compares it character for character.",
        "Choose that data center here, paste the client id and client secret, and Save. Then click Connect and approve access.",
        "Pick the Zoho Desk organization and the department new tickets go to, and save.",
        "On each form that should open tickets, choose Zoho Desk under Helpdesk.",
    ),
    origin_of=lambda row: zoho_desk_origin(row.data_center),
    recipient_detail="When a linked form is submitted, the visitor's name, email, phone, the form fields and recent conversation are sent as a ticket.",
)

DESCRIPTORS: dict[str, ProviderDescriptor] = {d.id: d for d in (_ZENDESK, _FRESHDESK, _ZOHO_DESK)}
PROVIDERS = tuple(DESCRIPTORS)


def descriptor(provider: str) -> ProviderDescriptor:
    try:
        return DESCRIPTORS[provider]
    except KeyError:
        raise ValueError("unknown helpdesk") from None


def connection_origin(row) -> str:
    """The API origin a stored connection sends tickets to, or ValueError."""
    info = descriptor(getattr(row, "provider", ""))
    if info.origin_of is None:
        raise ValueError("unknown helpdesk")
    return info.origin_of(row)


def selected_helpdesks(value) -> tuple:
    """The helpdesks a form's ``trigger.helpdesk_providers`` opens tickets in.

    Opt-in: when the key is absent the form opens no tickets (unlike CRM
    sync, where absent means every connected CRM).
    """
    return select_known(value, PROVIDERS, absent=())


def oauth_redirect_uri(provider: str) -> str:
    """The only redirect URI this app sends. The admin copies it; they do not type it."""
    if provider not in DESCRIPTORS or DESCRIPTORS[provider].auth_type != OAUTH:
        raise ValueError("unknown helpdesk")
    return f"{public_base_url()}/helpdesk/{provider}/oauth/callback"


def scope_string(provider: str) -> Optional[str]:
    scopes = descriptor(provider).scopes
    return ",".join(scopes) if scopes else None


def catalog() -> dict:
    return {
        "public_base_url": public_base_url(),
        "public_base_configured": public_base_configured(),
        "providers": [d.to_public() for d in DESCRIPTORS.values()],
    }
