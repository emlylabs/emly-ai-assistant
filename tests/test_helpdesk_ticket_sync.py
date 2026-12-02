"""Zendesk, Freshdesk and Zoho Desk ticket sync, with HTTP mocked.

One contract suite runs against all three adapters (open a ticket, note on
an open one, skip a closed one, map errors). The rest covers the strategy
and ledger, host checks, token refresh, the facade, dispatch, the widget
hook, the admin routes and the OAuth callback.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Callable
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from helpdesk.auth import BasicTokenAuth, ZohoOAuthAuth
from helpdesk.contracts import (
    ExistingTicket,
    HelpdeskAuthError,
    HelpdeskError,
    SupportRequest,
    require_ticket_id,
)
from helpdesk.formatting import ticket_body, ticket_subject
from helpdesk.freshdesk import FreshdeskAdapter
from helpdesk.providers import (
    TICKET_TAG,
    ZOHO_DESK_SCOPES,
    allow_zoho_desk_origin,
    catalog,
    normalize_subdomain,
    oauth_redirect_uri,
    selected_helpdesks,
    zendesk_origin,
    zoho_desk_origin,
)
from helpdesk.strategy import OpenOrNoteStrategy
from helpdesk.zendesk import ZendeskAdapter
from helpdesk.zoho_desk import ZohoDeskAdapter, ZohoDeskDirectory
from integrations.common.token_proxy import TokenRecord, TokenSource

SECRET = "s3cr3t-token-value"
ZD_ORG = "60001234"
ZD_DEPT = "1892000000006907"


def _run(coro):
    return asyncio.run(coro)


def _client(handler):
    def factory():
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return factory


def _request(**overrides) -> SupportRequest:
    fields = dict(
        email="ada@example.com",
        name="Ada Lovelace",
        phone="+15550100",
        message="My export keeps failing",
        form_title="contact_support",
        form_fields=(("Order number", "A-42"),),
        session_id="sess-1",
        conversation_url="https://bots.example.com/bots/acme/conversations?session_id=sess-1",
        transcript=(("user", "Hi, exports fail"), ("assistant", "Sorry to hear that")),
        captured_at=datetime(2026, 11, 30, 9, 0, 0),
    )
    fields.update(overrides)
    return SupportRequest(**fields)


class StaticToken:
    def __init__(self, token="access-token"):
        self.token = token
        self.rejected = []

    async def access_token(self):
        return self.token

    async def refresh_rejected(self, rejected):
        self.rejected.append(rejected)
        self.token = "fresh-token"
        return self.token


# --------------------------------------------------------------- fake helpdesks


class FakeDesk:
    """An in-memory helpdesk. Subclasses route one vendor's paths."""

    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.tickets: dict[str, dict] = {}
        self.notes: dict[str, list] = {}
        self.fail_with: tuple | None = None  # (status, json body)
        self.next_id = 101

    def new_id(self) -> str:
        value = str(self.next_id)
        self.next_id += 1
        return value

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.fail_with:
            status, body = self.fail_with
            return httpx.Response(status, json=body)
        return self.route(request, urlsplit(str(request.url)).path, json.loads(request.content or b"null"))

    def route(self, request, path, body):  # pragma: no cover - overridden
        raise NotImplementedError


class FakeZendesk(FakeDesk):
    def route(self, request, path, body):
        if request.method == "POST" and path == "/api/v2/tickets.json":
            ticket_id = self.new_id()
            self.tickets[ticket_id] = {"status": "new", **body["ticket"]}
            return httpx.Response(201, json={"ticket": {"id": int(ticket_id)}})
        match = re.fullmatch(r"/api/v2/tickets/(\d+)\.json", path)
        if match and match.group(1) not in self.tickets:
            return httpx.Response(404, json={"error": "RecordNotFound"})
        if match and request.method == "GET":
            return httpx.Response(200, json={"ticket": {"id": int(match.group(1)), **self.tickets[match.group(1)]}})
        if match and request.method == "PUT":
            fields = dict(body["ticket"])
            if "comment" in fields:
                self.notes.setdefault(match.group(1), []).append(fields.pop("comment"))
            self.tickets[match.group(1)].update(fields)
            return httpx.Response(200, json={"ticket": {"id": int(match.group(1))}})
        if path == "/api/v2/users/me.json":
            return httpx.Response(200, json={"user": {"id": 7, "role": "admin"}})
        return httpx.Response(404, json={"error": "InvalidEndpoint"})

    def close(self, ticket_id):
        self.tickets[ticket_id]["status"] = "solved"


class FakeFreshdesk(FakeDesk):
    def route(self, request, path, body):
        if request.method == "POST" and path == "/api/v2/tickets":
            ticket_id = self.new_id()
            self.tickets[ticket_id] = dict(body)
            return httpx.Response(201, json={"id": int(ticket_id), **body})
        match = re.fullmatch(r"/api/v2/tickets/(\d+)(/notes)?", path)
        if match and match.group(1) not in self.tickets:
            return httpx.Response(404, json={"code": "not_found"})
        if match and match.group(2) and request.method == "POST":
            self.notes.setdefault(match.group(1), []).append(body)
            return httpx.Response(201, json={"id": 9})
        if match and not match.group(2) and request.method == "PUT":
            self.tickets[match.group(1)].update(body)
            return httpx.Response(200, json={"id": int(match.group(1))})
        if match and request.method == "GET":
            return httpx.Response(200, json={"id": int(match.group(1)), **self.tickets[match.group(1)]})
        if path == "/api/v2/agents/me":
            return httpx.Response(200, json={"id": 7})
        return httpx.Response(404, json={"code": "not_found"})

    def close(self, ticket_id):
        self.tickets[ticket_id]["status"] = 5


class FakeZohoDesk(FakeDesk):
    def __init__(self):
        super().__init__()
        self.next_id = 1892000000101
        self.tags: dict[str, list] = {}

    def route(self, request, path, body):
        if path != "/api/v1/organizations":
            assert request.headers.get("orgId") == ZD_ORG
        if request.method == "POST" and path == "/api/v1/tickets":
            ticket_id = self.new_id()
            self.tickets[ticket_id] = {"statusType": "Open", "status": "Open", **body}
            return httpx.Response(200, json={"id": ticket_id})
        match = re.fullmatch(r"/api/v1/tickets/(\d+)(/comments|/associateTag)?", path)
        if match and match.group(1) not in self.tickets:
            return httpx.Response(404, json={"errorCode": "URL_NOT_FOUND"})
        if match and match.group(2) == "/comments":
            self.notes.setdefault(match.group(1), []).append(body)
            return httpx.Response(200, json={"id": "5"})
        if match and not match.group(2) and request.method == "PATCH":
            self.tickets[match.group(1)].update(body)
            if body.get("status") == "Closed":
                self.tickets[match.group(1)]["statusType"] = "Closed"
            return httpx.Response(200, json={"id": match.group(1)})
        if match and match.group(2) == "/associateTag":
            self.tags[match.group(1)] = body["tags"]
            return httpx.Response(200, json={"data": []})
        if match and request.method == "GET":
            return httpx.Response(200, json={"id": match.group(1), **self.tickets[match.group(1)]})
        if path == "/api/v1/departments":
            return httpx.Response(200, json={"data": [{"id": ZD_DEPT, "name": "Support"}]})
        if path == "/api/v1/organizations":
            return httpx.Response(200, json={"data": [{"id": int(ZD_ORG), "companyName": "Acme"}]})
        return httpx.Response(404, json={"errorCode": "URL_NOT_FOUND"})

    def close(self, ticket_id):
        self.tickets[ticket_id]["statusType"] = "Closed"


@dataclass
class Spec:
    name: str
    desk: Callable[[], FakeDesk]
    build: Callable[[FakeDesk], object]
    expected_auth: str
    ticket_id_example: str


def _basic(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


SPECS = [
    Spec(
        "zendesk",
        FakeZendesk,
        lambda desk: ZendeskAdapter(
            BasicTokenAuth("agent@acme.com/token", SECRET), "acme", client_factory=_client(desk.handler)
        ),
        _basic("agent@acme.com/token", SECRET),
        "101",
    ),
    Spec(
        "freshdesk",
        FakeFreshdesk,
        lambda desk: FreshdeskAdapter(BasicTokenAuth(SECRET, "X"), "acme", client_factory=_client(desk.handler)),
        _basic(SECRET, "X"),
        "101",
    ),
    Spec(
        "zoho_desk",
        FakeZohoDesk,
        lambda desk: ZohoDeskAdapter(
            ZohoOAuthAuth(StaticToken()), "https://desk.zoho.com", ZD_ORG, ZD_DEPT,
            client_factory=_client(desk.handler),
        ),
        "Zoho-oauthtoken access-token",
        "1892000000101",
    ),
]


# --------------------------------------------------------------- contract suite


@pytest.mark.parametrize("spec", SPECS, ids=lambda s: s.name)
def test_adapter_creates_a_ticket_for_the_requester(spec):
    desk = spec.desk()
    adapter = spec.build(desk)
    req = _request()
    ticket_id = _run(adapter.create_ticket(req, ticket_subject(req), ticket_body(req)))
    assert ticket_id == spec.ticket_id_example
    assert desk.calls[0].headers["Authorization"] == spec.expected_auth
    stored = json.dumps(desk.tickets[ticket_id])
    assert "ada@example.com" in stored
    assert "A-42" in stored  # form field reached the body
    assert "Contact support: Ada Lovelace" in stored


@pytest.mark.parametrize("spec", SPECS, ids=lambda s: s.name)
def test_adapter_reports_open_and_closed_tickets(spec):
    desk = spec.desk()
    adapter = spec.build(desk)
    req = _request()
    ticket_id = _run(adapter.create_ticket(req, "s", "b"))
    found = _run(adapter.open_ticket(ticket_id))
    assert isinstance(found, ExistingTicket) and found.id == ticket_id
    desk.close(ticket_id)
    assert _run(adapter.open_ticket(ticket_id)) is None
    assert _run(adapter.open_ticket("999")) is None  # deleted / unknown


@pytest.mark.parametrize("spec", SPECS, ids=lambda s: s.name)
def test_adapter_adds_a_private_note(spec):
    desk = spec.desk()
    adapter = spec.build(desk)
    ticket_id = _run(adapter.create_ticket(_request(), "s", "b"))
    _run(adapter.add_note(ExistingTicket(id=ticket_id), "second submission"))
    (note,) = desk.notes[ticket_id]
    assert "second submission" in json.dumps(note)
    private = note.get("public") is False or note.get("private") is True or note.get("isPublic") is False
    assert private, note


@pytest.mark.parametrize("spec", SPECS, ids=lambda s: s.name)
def test_adapter_error_is_safe_to_show(spec):
    desk = spec.desk()
    desk.fail_with = (422, {"errorCode": "INVALID_DATA", "code": "invalid_value", "error": "RecordInvalid"})
    adapter = spec.build(desk)
    with pytest.raises(HelpdeskError) as caught:
        _run(adapter.create_ticket(_request(), "s", "b"))
    assert str(caught.value).startswith(spec.name)
    assert SECRET not in str(caught.value)


@pytest.mark.parametrize("spec", SPECS, ids=lambda s: s.name)
def test_adapter_rejected_credentials_are_an_auth_error(spec):
    desk = spec.desk()
    desk.fail_with = (403, {"code": "access_denied"})
    with pytest.raises(HelpdeskAuthError):
        _run(spec.build(desk).verify())


@pytest.mark.parametrize("spec", SPECS, ids=lambda s: s.name)
def test_adapter_verify_passes_with_good_credentials(spec):
    desk = spec.desk()
    _run(spec.build(desk).verify())


def test_ticket_ids_from_a_response_cannot_change_the_path():
    for bad in ("../admin", "12/notes", "1e9", "", None, "9" * 40):
        with pytest.raises(HelpdeskError):
            require_ticket_id(bad)
    assert require_ticket_id(101) == "101"


# --------------------------------------------------------------- vendor specifics


def test_zendesk_verify_refuses_the_anonymous_user_and_end_users():
    def anonymous(_request):
        return httpx.Response(200, json={"user": {"id": None, "role": "end-user"}})

    adapter = ZendeskAdapter(BasicTokenAuth("a/token", "t"), "acme", client_factory=_client(anonymous))
    with pytest.raises(HelpdeskAuthError):
        _run(adapter.verify())

    def end_user(_request):
        return httpx.Response(200, json={"user": {"id": 5, "role": "end-user"}})

    adapter = ZendeskAdapter(BasicTokenAuth("a/token", "t"), "acme", client_factory=_client(end_user))
    with pytest.raises(HelpdeskError, match="end user"):
        _run(adapter.verify())


def test_zendesk_ticket_is_tagged_and_note_is_internal():
    desk = FakeZendesk()
    adapter = SPECS[0].build(desk)
    ticket_id = _run(adapter.create_ticket(_request(), "s", "b"))
    assert desk.tickets[ticket_id]["tags"] == [TICKET_TAG]
    assert desk.tickets[ticket_id]["requester"] == {"email": "ada@example.com", "name": "Ada Lovelace"}


def test_freshdesk_ticket_body_is_escaped_html():
    desk = FakeFreshdesk()
    adapter = SPECS[1].build(desk)
    ticket_id = _run(adapter.create_ticket(_request(), "s", "<script>x</script>\nline two"))
    ticket = desk.tickets[ticket_id]
    assert ticket["description"] == "&lt;script&gt;x&lt;/script&gt;<br>line two"
    assert (ticket["status"], ticket["source"], ticket["tags"]) == (2, 7, [TICKET_TAG])


def test_zoho_desk_ticket_goes_to_the_department_and_is_tagged():
    desk = FakeZohoDesk()
    adapter = SPECS[2].build(desk)
    ticket_id = _run(adapter.create_ticket(_request(name="Ada"), "s", "b"))
    ticket = desk.tickets[ticket_id]
    assert ticket["departmentId"] == ZD_DEPT
    assert ticket["contact"] == {"email": "ada@example.com", "lastName": "Ada", "phone": "+15550100"}
    assert desk.tags[ticket_id] == [TICKET_TAG]


def test_zoho_desk_tag_failure_does_not_fail_the_ticket():
    desk = FakeZohoDesk()
    original = desk.route

    def route(request, path, body):
        if path.endswith("/associateTag"):
            return httpx.Response(403, json={"errorCode": "FORBIDDEN"})
        return original(request, path, body)

    desk.route = route
    assert _run(SPECS[2].build(desk).create_ticket(_request(), "s", "b"))


def test_zoho_desk_refreshes_once_on_401():
    tokens = StaticToken("stale")
    seen = []

    def handler(request):
        seen.append(request.headers["Authorization"])
        if request.headers["Authorization"].endswith("stale"):
            return httpx.Response(401, json={"errorCode": "INVALID_OAUTH"})
        return httpx.Response(200, json={"data": []})

    adapter = ZohoDeskAdapter(ZohoOAuthAuth(tokens), "https://desk.zoho.eu", ZD_ORG, ZD_DEPT,
                              client_factory=_client(handler))
    _run(adapter.verify())
    assert seen == ["Zoho-oauthtoken stale", "Zoho-oauthtoken fresh-token"]
    assert tokens.rejected == ["stale"]


def test_zoho_desk_refreshes_a_due_token_through_the_proxy():
    from helpdesk.token_proxy import HelpdeskTokenProxy

    class Source(TokenSource):
        def __init__(self):
            self.saved = None

        async def load(self):
            past = datetime.utcnow() - timedelta(hours=2)
            return TokenRecord("old", "refresh-1", past, 3600, past + timedelta(hours=1))

        async def refresh(self, refresh_token):
            assert refresh_token == "refresh-1"
            now = datetime.utcnow()
            return TokenRecord("new", None, now, 3600, now + timedelta(hours=1))

        async def save(self, record):
            self.saved = record

    source = Source()
    proxy = HelpdeskTokenProxy(f"conn-{uuid.uuid4().hex}", source)
    assert _run(proxy.access_token()) == "new"
    assert source.saved.refresh_token == "refresh-1"  # Zoho omitted it; the old one is kept


def test_zoho_desk_directory_lists_organizations_and_departments():
    desk = FakeZohoDesk()
    auth = ZohoOAuthAuth(StaticToken())
    orgs = _run(ZohoDeskDirectory(auth, "https://desk.zoho.com", client_factory=_client(desk.handler)).organizations())
    assert orgs == [{"id": ZD_ORG, "name": "Acme"}]
    depts = _run(ZohoDeskDirectory(auth, "https://desk.zoho.com", ZD_ORG,
                                   client_factory=_client(desk.handler)).departments())
    assert depts == [{"id": ZD_DEPT, "name": "Support"}]


# --------------------------------------------------------------- hosts and catalog


def test_subdomains_cannot_leave_the_vendor_domain():
    assert zendesk_origin("acme") == "https://acme.zendesk.com"
    assert normalize_subdomain("https://Acme.zendesk.com/", ".zendesk.com") == "acme"
    assert normalize_subdomain("acme.freshdesk.com", ".freshdesk.com") == "acme"
    for bad in ("evil.com", "acme.zendesk.com.evil", "a/b", "a@b", "a:443", "", "-acme", "x" * 64,
                "http://acme.zendesk.com", "https://acme.zendesk.com/agent", "https://u:p@acme.zendesk.com",
                "acme#", "acme?x=1"):
        with pytest.raises(ValueError):
            normalize_subdomain(bad, ".zendesk.com")


def test_zoho_desk_hosts_are_an_allowlist():
    assert zoho_desk_origin("eu") == "https://desk.zoho.eu"
    assert allow_zoho_desk_origin("https://desk.zoho.com.au/") == "https://desk.zoho.com.au"
    for bad in ("https://desk.zoho.com.evil.io", "http://desk.zoho.com", "https://evil.com"):
        with pytest.raises(ValueError):
            allow_zoho_desk_origin(bad)
    with pytest.raises(ValueError):
        zoho_desk_origin("mars")


def test_forms_opt_in_to_helpdesks():
    assert selected_helpdesks(None) == ()  # absent: no tickets (CRM is the opposite)
    assert selected_helpdesks([]) == ()
    assert selected_helpdesks(["Zendesk", "zoho_desk", "zendesk", "kayako"]) == ("zendesk", "zoho_desk")
    assert selected_helpdesks("freshdesk, zendesk") == ("freshdesk", "zendesk")
    assert selected_helpdesks({"zendesk": True}) == ()


def test_catalog_and_redirect(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://bots.example.com")
    data = catalog()
    ids = [p["id"] for p in data["providers"]]
    assert ids == ["zendesk", "freshdesk", "zoho_desk"]
    zoho = data["providers"][2]
    assert zoho["redirect_url"] == "https://bots.example.com/helpdesk/zoho_desk/oauth/callback"
    assert zoho["scopes"] == list(ZOHO_DESK_SCOPES)
    assert "redirect_url" not in data["providers"][0]
    secret_fields = {f["key"] for p in data["providers"] for f in p["fields"] if f["kind"] == "secret"}
    assert secret_fields == {"api_token", "client_secret"}
    with pytest.raises(ValueError):
        oauth_redirect_uri("zendesk")


def test_zoho_desk_authorize_url_uses_desk_scopes():
    from helpdesk.oauth import ZohoDeskOAuth

    url = ZohoDeskOAuth().authorize_url(
        client_id="cid", redirect_uri="https://bots.example.com/helpdesk/zoho_desk/oauth/callback",
        state="s", accounts_server="https://accounts.zoho.eu",
    )
    parts = urlsplit(url)
    assert parts.netloc == "accounts.zoho.eu"
    assert parse_qs(parts.query)["scope"] == [",".join(ZOHO_DESK_SCOPES)]


# --------------------------------------------------------------- strategy and formatting


class MemoryLedger:
    def __init__(self):
        self.rows = {}
        self.touched = []

    def last_ticket(self, connection_id, email):
        return self.rows.get((connection_id, email.lower()))

    def remember(self, bot_id, connection_id, email, ticket_id):
        self.rows[(connection_id, email.lower())] = ticket_id

    def touch(self, connection_id, email):
        self.touched.append((connection_id, email))


@pytest.mark.parametrize("spec", SPECS, ids=lambda s: s.name)
def test_strategy_opens_then_notes_then_reopens(spec):
    desk = spec.desk()
    adapter = spec.build(desk)
    strategy = OpenOrNoteStrategy(MemoryLedger())

    first = _run(strategy.sync(adapter, _request(), bot_id="b", connection_id="c"))
    second = _run(strategy.sync(adapter, _request(email="ADA@example.com"), bot_id="b", connection_id="c"))
    assert first == second and len(desk.tickets) == 1
    assert len(desk.notes[first]) == 1

    desk.close(first)
    third = _run(strategy.sync(adapter, _request(), bot_id="b", connection_id="c"))
    assert third != first and len(desk.tickets) == 2


def test_strategy_ignores_a_request_without_an_email():
    desk = FakeZendesk()
    result = _run(OpenOrNoteStrategy(MemoryLedger()).sync(
        SPECS[0].build(desk), _request(email="not-an-email"), bot_id="b", connection_id="c"))
    assert result == "" and desk.calls == []


def test_ticket_text_keeps_who_and_what_first():
    req = _request(transcript=tuple(("user", f"turn {i}") for i in range(30)))
    body = ticket_body(req)
    assert body.startswith('Submitted 2026-11-30 09:00 UTC through the "Contact support" form.')
    assert "Email: ada@example.com" in body and "- Order number: A-42" in body
    assert "turn 9" not in body and "turn 29" in body  # last 20 turns only
    assert "Visitor: turn 29" in body
    assert ticket_subject(_request(name="", form_title="")) == "Website chat: ada@example.com"
    huge = ticket_body(_request(message="x" * 50000))
    assert len(huge) == 30000 and "Email: ada@example.com" in huge


def test_request_from_widget_reads_contact_fields_and_answers():
    from helpdesk.capture import form_fields, request_from_widget

    payload = {
        "form_title": "contact_support",
        "session_id": "",
        "action_payload": json.dumps({
            "field": "ada@example.com", "full_name": "Ada Lovelace", "order_number": "A-42",
            "topics": ["billing", "export"], "form_title": "contact_support", "message": "Export fails",
        }),
    }
    req = request_from_widget("bot-x", payload)
    assert (req.email, req.name, req.message) == ("ada@example.com", "Ada Lovelace", "Export fails")
    assert ("Order number", "A-42") in req.form_fields
    assert ("Topics", "billing, export") in req.form_fields
    assert all(label != "Form title" for label, _ in req.form_fields)
    assert req.transcript == () and req.conversation_url == ""
    assert request_from_widget("bot-x", {"action_payload": {"name": "No email"}}) is None
    assert form_fields({"empty": "", "flag": True}) == ()


# --------------------------------------------------------------- persistence


def _bot():
    from models.bots import Bots

    return Bots.insert(id=f"bot-{uuid.uuid4().hex[:8]}", slug=f"hd-{uuid.uuid4().hex[:8]}", name="Help")


def _zoho_desk_connected(bot_id, *, org=ZD_ORG, dept=ZD_DEPT):
    from models.helpdesk_connections import HelpdeskConnections

    row_id = HelpdeskConnections.save_oauth_client(
        bot_id, "zoho_desk", client_id="cid", client_secret="csecret", data_center="us")
    now = datetime.utcnow()
    HelpdeskConnections.save_tokens(row_id, access_token="access", refresh_token="refresh", issued_at=now,
                                    expires_in=3600, expires_at=now + timedelta(hours=1))
    if org:
        HelpdeskConnections.save_zoho_desk_settings(row_id, org_id=org, department_id=dept)
    return row_id


def test_api_token_credentials_are_sealed_and_never_public(isolated_db):
    from models.helpdesk_connections import HelpdeskConnection, HelpdeskConnections, to_public

    bot = _bot()
    with pytest.raises(ValueError):
        HelpdeskConnections.save_api_token(bot.id, "zendesk", subdomain="acme", api_token=SECRET,
                                           account_email="nope")
    with pytest.raises(ValueError):
        HelpdeskConnections.save_api_token(bot.id, "freshdesk", subdomain="evil.com", api_token=SECRET)
    row_id = HelpdeskConnections.save_api_token(bot.id, "zendesk", subdomain="https://acme.zendesk.com",
                                                api_token=SECRET, account_email="agent@acme.com")
    row = HelpdeskConnection.get_by_id(row_id)
    assert row.subdomain == "acme" and row.status == "pending"
    assert SECRET not in row.api_token_encrypted
    public = to_public(row)
    assert SECRET not in json.dumps(public)
    assert public["has_token"] is True and public["ready"] is False
    # A blank token keeps the stored one.
    HelpdeskConnections.save_api_token(bot.id, "zendesk", subdomain="acme2", api_token="",
                                       account_email="agent@acme.com")
    assert HelpdeskConnection.get_by_id(row_id).api_token_encrypted == row.api_token_encrypted


def test_syncable_needs_ready_credentials_and_a_selection(isolated_db):
    from models.helpdesk_connections import HelpdeskConnections

    bot = _bot()
    token_id = HelpdeskConnections.save_api_token(bot.id, "freshdesk", subdomain="acme", api_token=SECRET)
    assert HelpdeskConnections.has_syncable(bot.id, ("freshdesk",)) is False  # pending until verified
    HelpdeskConnections.mark_connected(token_id)
    assert HelpdeskConnections.has_syncable(bot.id, ("freshdesk",)) is True
    assert HelpdeskConnections.has_syncable(bot.id, ()) is False
    assert HelpdeskConnections.has_syncable(bot.id, ("zendesk",)) is False

    _zoho_desk_connected(bot.id, org=None)
    assert HelpdeskConnections.has_syncable(bot.id, ("zoho_desk",)) is False  # no department yet
    row = HelpdeskConnections.get(bot.id, "zoho_desk")
    HelpdeskConnections.save_zoho_desk_settings(row.id, org_id=ZD_ORG, department_id=ZD_DEPT)
    providers = sorted(r.provider for r in HelpdeskConnections.list_syncable(bot.id, ("freshdesk", "zoho_desk")))
    assert providers == ["freshdesk", "zoho_desk"]


def test_ledger_keys_requesters_by_keyed_hash(isolated_db):
    from models.helpdesk_connections import HelpdeskTicket, HelpdeskTickets

    bot = _bot()
    HelpdeskTickets.remember(bot.id, "conn-1", "Ada@Example.com", "101")
    assert HelpdeskTickets.last_ticket("conn-1", "ada@example.com") == "101"
    assert HelpdeskTickets.last_ticket("conn-2", "ada@example.com") is None
    HelpdeskTickets.remember(bot.id, "conn-1", "ada@example.com", "202")
    assert HelpdeskTickets.last_ticket("conn-1", "ada@example.com") == "202"
    (row,) = HelpdeskTicket.select().where(HelpdeskTicket.bot_id == bot.id)
    assert "ada" not in row.requester_key.lower() and len(row.requester_key) == 64
    assert HelpdeskTickets.purge_older_than(bot.id, datetime.utcnow() + timedelta(seconds=1)) == 1


def test_disconnect_drops_the_ledger(isolated_db):
    from models.helpdesk_connections import HelpdeskConnections, HelpdeskTickets

    bot = _bot()
    row_id = HelpdeskConnections.save_api_token(bot.id, "freshdesk", subdomain="acme", api_token=SECRET)
    HelpdeskTickets.remember(bot.id, row_id, "ada@example.com", "101")
    assert HelpdeskConnections.disconnect(bot.id, "freshdesk") is True
    assert HelpdeskTickets.last_ticket(row_id, "ada@example.com") is None


def test_factory_builds_each_registered_helpdesk(isolated_db):
    from helpdesk.factory import HelpdeskProviderFactory
    from models.helpdesk_connections import HelpdeskConnections

    bot = _bot()
    factory = HelpdeskProviderFactory.with_defaults()
    HelpdeskConnections.save_api_token(bot.id, "zendesk", subdomain="acme", api_token=SECRET,
                                       account_email="agent@acme.com")
    HelpdeskConnections.save_api_token(bot.id, "freshdesk", subdomain="acme", api_token=SECRET)
    _zoho_desk_connected(bot.id)
    built = {row.provider: factory.build(row) for row in HelpdeskConnections.list_for_bot(bot.id)}
    assert isinstance(built["zendesk"], ZendeskAdapter)
    assert isinstance(built["freshdesk"], FreshdeskAdapter)
    assert isinstance(built["zoho_desk"], ZohoDeskAdapter)
    with pytest.raises(HelpdeskError):
        factory.build(SimpleNamespace(provider="kayako"))
    custom = HelpdeskProviderFactory()
    custom.register("kayako", lambda row, clients: "built")
    assert custom.build(SimpleNamespace(provider="kayako")) == "built"


def test_factory_refuses_zoho_desk_without_a_department(isolated_db):
    from helpdesk.factory import HelpdeskProviderFactory
    from models.helpdesk_connections import HelpdeskConnections

    bot = _bot()
    _zoho_desk_connected(bot.id, org=None)
    with pytest.raises(HelpdeskError, match="department"):
        HelpdeskProviderFactory.with_defaults().build(HelpdeskConnections.get(bot.id, "zoho_desk"))


# --------------------------------------------------------------- facade and dispatch


def test_facade_records_one_failure_and_still_syncs_the_rest(isolated_db):
    from helpdesk.facade import TicketSyncFacade
    from models.helpdesk_connections import HelpdeskConnections

    bot = _bot()
    for provider in ("zendesk", "freshdesk"):
        row_id = HelpdeskConnections.save_api_token(bot.id, provider, subdomain="acme", api_token=SECRET,
                                                    account_email="agent@acme.com")
        HelpdeskConnections.mark_connected(row_id)

    synced = []

    class Factory:
        def build(self, row):
            if row.provider == "zendesk":
                raise HelpdeskError("zendesk RecordInvalid")
            return row.provider

    class Strategy:
        async def sync(self, provider, request, *, bot_id, connection_id):
            synced.append(provider)
            return "1"

    facade = TicketSyncFacade(factory=Factory(), strategy=Strategy())
    _run(facade.sync_bot(bot.id, _request(), ("zendesk", "freshdesk")))
    assert synced == ["freshdesk"]
    zendesk = HelpdeskConnections.get(bot.id, "zendesk")
    assert (zendesk.status, zendesk.last_error) == ("error", "zendesk RecordInvalid")
    synced.clear()
    _run(facade.sync_bot(bot.id, _request(), ()))
    assert synced == []


def test_dispatch_starts_nothing_unless_a_ready_helpdesk_was_picked(monkeypatch):
    from helpdesk import dispatch
    from models.helpdesk_connections import HelpdeskConnections

    started = []
    monkeypatch.setattr(dispatch.threading, "Thread",
                        lambda *a, **k: started.append(k) or SimpleNamespace(start=lambda: None))
    ready = {"value": False}
    monkeypatch.setattr(HelpdeskConnections, "has_syncable", lambda bot_id, providers: ready["value"])
    monkeypatch.setattr(dispatch, "request_from_widget", lambda bot_id, payload, user: _request())

    dispatch.schedule_widget_ticket("bot", {"email": "ada@example.com"}, None, providers=())
    dispatch.schedule_widget_ticket("bot", {"email": "ada@example.com"}, None, providers=("zendesk",))
    assert started == []
    ready["value"] = True
    dispatch.schedule_widget_ticket("bot", {"email": "ada@example.com"}, None, providers=("zendesk",))
    assert started and started[0]["args"][2] == ("zendesk",)
    assert started[0]["name"] == "helpdesk-ticket-sync"


def test_widget_reads_the_form_helpdesk_selection_and_keeps_it_private(monkeypatch):
    from routes import widget

    forms = [
        {"Support": {"form_schema": {"id": "support_form", "name": "Support"},
                     "trigger": {"helpdesk_providers": ["zendesk"], "crm_providers": []}}},
        {"Demo": {"form_schema": {"id": "demo"}, "trigger": {}}},
    ]

    class FakeConfig:
        def model_dump(self, mode="json"):
            return {"c_forms_selected": forms}

    monkeypatch.setattr(widget, "get_config_for_bot", lambda _bot_id: FakeConfig())
    assert widget._form_helpdesk_providers("bot", "support_form") == ("zendesk",)
    assert widget._form_helpdesk_providers("bot", "demo") == ()
    assert widget._form_helpdesk_providers("bot", "nope") == ()
    assert widget._form_helpdesk_providers("bot", None) == ()
    public = widget._scrub_cforms(forms)
    assert "helpdesk_providers" not in public[0]["Support"]["trigger"]


# --------------------------------------------------------------- admin routes and callback


@pytest.fixture
def admin_api(isolated_db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from helpdesk.factory import HelpdeskProviderFactory
    from models.admin_bot_memberships import AdminBotMemberships
    from models.admin_users import AdminUsers
    from routes import admin_helpdesk
    from services.auth.dependencies import get_admin

    desk = FakeFreshdesk()
    monkeypatch.setattr(HelpdeskProviderFactory, "_instance",
                        HelpdeskProviderFactory.with_defaults(client_factory=_client(desk.handler)))
    bot = _bot()
    admin = AdminUsers.insert(id=f"adm-{uuid.uuid4().hex[:8]}", email=f"{uuid.uuid4().hex[:8]}@example.com",
                              is_active=True)
    AdminBotMemberships.grant(id=f"mbr-{uuid.uuid4().hex[:8]}", admin_id=admin.id, bot_id=bot.id, role="owner")
    app = FastAPI()
    app.include_router(admin_helpdesk.router, prefix="/api/admin")
    app.dependency_overrides[get_admin] = lambda: admin
    return TestClient(app), bot, desk


def test_saving_an_api_token_verifies_it(admin_api):
    client, bot, desk = admin_api
    r = client.put(f"/api/admin/bots/{bot.slug}/helpdesk/freshdesk",
                   json={"subdomain": "acme", "api_token": SECRET})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "connected" and r.json()["ready"] is True
    assert SECRET not in r.text
    assert urlsplit(str(desk.calls[-1].url)).path == "/api/v2/agents/me"

    desk.fail_with = (401, {"code": "invalid_credentials"})
    r = client.post(f"/api/admin/bots/{bot.slug}/helpdesk/freshdesk/test")
    assert (r.json()["status"], r.json()["last_error"]) == ("error", "freshdesk invalid_credentials")

    r = client.put(f"/api/admin/bots/{bot.slug}/helpdesk/freshdesk", json={"subdomain": "evil.com/x"})
    assert r.status_code == 400
    assert client.put(f"/api/admin/bots/{bot.slug}/helpdesk/kayako", json={}).status_code == 404

    listed = client.get(f"/api/admin/bots/{bot.slug}/helpdesk").json()
    assert [c["provider"] for c in listed] == ["freshdesk"]
    assert client.delete(f"/api/admin/bots/{bot.slug}/helpdesk/freshdesk").json() == {"status": "disconnected"}
    assert client.get(f"/api/admin/bots/{bot.slug}/helpdesk").json() == []


def test_zoho_desk_oauth_start_requires_saved_credentials(admin_api, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://bots.example.com")
    client, bot, _desk = admin_api
    assert client.post(f"/api/admin/bots/{bot.slug}/helpdesk/zoho_desk/oauth/start").status_code == 400
    assert client.post(f"/api/admin/bots/{bot.slug}/helpdesk/zendesk/oauth/start").status_code == 400
    r = client.put(f"/api/admin/bots/{bot.slug}/helpdesk/zoho_desk",
                   json={"client_id": "cid", "client_secret": "csecret", "data_center": "eu"})
    assert r.json()["status"] == "pending"
    url = client.post(f"/api/admin/bots/{bot.slug}/helpdesk/zoho_desk/oauth/start").json()["authorize_url"]
    query = parse_qs(urlsplit(url).query)
    assert url.startswith("https://accounts.zoho.eu/oauth/v2/auth?")
    assert query["redirect_uri"] == ["https://bots.example.com/helpdesk/zoho_desk/oauth/callback"]


def test_oauth_callback_connects_and_preselects_a_single_org(isolated_db, monkeypatch):
    from channels.auth.state import issue
    from helpdesk.factory import HelpdeskProviderFactory
    from helpdesk.oauth import ZohoDeskOAuth
    from integrations.common.oauth import TokenGrant
    from models.helpdesk_connections import HelpdeskConnections
    from routes import helpdesk_oauth

    desk = FakeZohoDesk()
    monkeypatch.setattr(HelpdeskProviderFactory, "_instance",
                        HelpdeskProviderFactory.with_defaults(client_factory=_client(desk.handler)))
    bot = _bot()
    HelpdeskConnections.save_oauth_client(bot.id, "zoho_desk", client_id="cid", client_secret="csecret",
                                          data_center="us")
    seen = {}

    async def fake_exchange(self, **kwargs):
        seen.update(kwargs)
        return TokenGrant(access_token="a", refresh_token="r", expires_in=3600,
                          api_domain="https://www.zohoapis.com")

    monkeypatch.setattr(ZohoDeskOAuth, "exchange", fake_exchange)

    crm_state = issue({"purpose": "crm", "bot_id": bot.id, "provider": "zoho_desk", "redirect_to": "/"})
    response = _run(helpdesk_oauth.helpdesk_oauth_callback("zoho_desk", code="abc", state=crm_state))
    assert "helpdesk_error=state" in response.headers["location"]
    assert seen == {}

    state = issue({"purpose": "helpdesk", "bot_id": bot.id, "provider": "zoho_desk",
                   "redirect_to": f"/bots/{bot.slug}/helpdesk"})
    response = _run(helpdesk_oauth.helpdesk_oauth_callback("zoho_desk", code="abc", state=state))
    assert response.headers["location"] == f"/bots/{bot.slug}/helpdesk?helpdesk=connected"
    assert seen["accounts_server"] == "https://accounts.zoho.com"
    row = HelpdeskConnections.get(bot.id, "zoho_desk")
    assert (row.status, row.org_id, row.department_id) == ("connected", ZD_ORG, ZD_DEPT)
    assert HelpdeskConnections.has_syncable(bot.id, ("zoho_desk",)) is True


def test_bot_purge_and_data_recipients_cover_helpdesks(isolated_db, monkeypatch):
    from models.helpdesk_connections import HelpdeskConnection, HelpdeskConnections, HelpdeskTicket, HelpdeskTickets
    from services import bot_purge, data_recipients

    bot = _bot()
    row_id = HelpdeskConnections.save_api_token(bot.id, "zendesk", subdomain="acme", api_token=SECRET,
                                                account_email="agent@acme.com")
    HelpdeskConnections.mark_connected(row_id)
    HelpdeskTickets.remember(bot.id, row_id, "ada@example.com", "101")
    rows = data_recipients._helpdesk_rows(bot.id)
    assert len(rows) == 1 and "acme.zendesk.com" in json.dumps(rows)

    monkeypatch.setattr(bot_purge, "get_rag_manager", lambda: SimpleNamespace(delete_bot=lambda *_: None))
    from models.bots import Bots

    bot_purge.purge_one(Bots.get_by_id(bot.id))
    assert HelpdeskConnection.select().where(HelpdeskConnection.bot_id == bot.id).count() == 0
    assert HelpdeskTicket.select().where(HelpdeskTicket.bot_id == bot.id).count() == 0


def test_rotate_script_reencrypts_helpdesk_secrets(isolated_db, monkeypatch):
    from cryptography.fernet import Fernet

    from models.bot_channels import BotChannel
    from models.bots import Bot
    from models.helpdesk_connections import HelpdeskConnection, HelpdeskConnections
    from scripts.rotate_bot_secrets import rotate_all
    from services import secrets

    old_key, new_key = Fernet.generate_key().decode(), Fernet.generate_key().decode()

    def use(current, previous=None):
        monkeypatch.setenv("BOT_SECRETS_KEY", current)
        if previous:
            monkeypatch.setenv("BOT_SECRETS_KEY_PREVIOUS", previous)
        else:
            monkeypatch.delenv("BOT_SECRETS_KEY_PREVIOUS", raising=False)
        secrets.reset_for_tests()

    Bot.update(api_key_encrypted=None).execute()
    BotChannel.update(credentials_encrypted=None).execute()
    HelpdeskConnection.delete().execute()
    try:
        use(old_key)
        bot = _bot()
        row_id = HelpdeskConnections.save_api_token(bot.id, "freshdesk", subdomain="acme", api_token=SECRET)
        use(new_key, previous=old_key)
        assert rotate_all() == {"rotated": 1, "failed": []}
        use(new_key)
        assert secrets.decrypt(HelpdeskConnection.get_by_id(row_id).api_token_encrypted) == SECRET
    finally:
        HelpdeskConnection.delete().execute()
        monkeypatch.undo()
        secrets.reset_for_tests()
