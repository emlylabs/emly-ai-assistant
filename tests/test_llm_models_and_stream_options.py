"""The model picker's ``/models`` lookup, and ``stream_options`` only on streaming calls.

Some OpenAI-compatible gateways refuse ``stream_options`` on a request that
is not streaming. The runtime used to send it on every call.
"""
from __future__ import annotations

import json
import uuid

import httpx
import pytest

from services import llm_models
from services.llm_models import ModelListError, check_endpoint, fetch_models, parse_models, pick_key, same_endpoint

KEY = "sk-test-key"


# --------------------------------------------------------------- stream_options


def _chat_completion():
    return {
        "id": "c1", "object": "chat.completion", "created": 0, "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _sse():
    chunk = {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "m",
             "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}]}
    usage = {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "m", "choices": [],
             "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
    return f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(usage)}\n\ndata: [DONE]\n\n".encode()


def test_stream_options_only_go_on_streaming_requests():
    from langchain_openai import ChatOpenAI

    from agents.conversation_agent import runtime_llm_kwargs
    from services.llm_settings import LLMSettings

    sent = []

    def handler(request):
        body = json.loads(request.content)
        sent.append(body)
        if body.get("stream"):
            return httpx.Response(200, content=_sse(), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=_chat_completion())

    kwargs = runtime_llm_kwargs(LLMSettings(model="m", endpoint="https://gateway.example/v1", api_key=KEY))
    assert "stream_options" not in kwargs
    llm = ChatOpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(handler)))

    llm.invoke("hi")
    assert "stream_options" not in sent[-1] and not sent[-1].get("stream")

    chunks = list(llm.stream("hi"))
    assert sent[-1]["stream"] is True
    assert sent[-1]["stream_options"] == {"include_usage": True}
    assert any(getattr(c, "usage_metadata", None) for c in chunks)  # usage still reaches telemetry


# --------------------------------------------------------------- model list helpers


def test_parse_models_keeps_ids_and_names_only():
    payload = {"object": "list", "data": [
        {"id": "openai/gpt-4o-mini", "name": "GPT-4o mini", "pricing": {"x": 1}},
        {"id": "anthropic/claude-x", "object": "model"},
        {"id": "openai/gpt-4o-mini"},  # duplicate
        {"id": ""}, {"id": "x" * 500}, {"id": 42}, {"id": "bad\nid"}, "plain-id", 7,
    ]}
    models = [m.to_public() for m in parse_models(payload)]
    assert models == [
        {"id": "anthropic/claude-x"},
        {"id": "openai/gpt-4o-mini", "name": "GPT-4o mini"},
        {"id": "plain-id"},
    ]
    with pytest.raises(ModelListError):
        parse_models({"error": "nope"})


def test_a_saved_key_only_goes_to_its_own_endpoint():
    saved = "https://openrouter.ai/api/v1"
    assert pick_key("https://openrouter.ai/api/v1/", "", saved, "saved") == "saved"
    assert pick_key("HTTPS://OpenRouter.ai/api/v1", None, saved, "saved") == "saved"
    assert pick_key("https://evil.example/v1", "typed", saved, "saved") == "typed"
    with pytest.raises(ModelListError, match="only sent to the endpoint"):
        pick_key("https://evil.example/v1", "", saved, "saved")
    with pytest.raises(ModelListError, match="Enter an API key"):
        pick_key("https://openrouter.ai/api/v1", "", None, None)
    assert not same_endpoint("https://openrouter.ai/api/v1", "https://openrouter.ai/api/v2")
    assert not same_endpoint("http://openrouter.ai/api/v1", "https://openrouter.ai/api/v1")


def test_endpoint_checks_and_allowlist(monkeypatch):
    monkeypatch.delenv("LLM_ENDPOINT_ALLOWLIST", raising=False)
    assert check_endpoint(" https://api.openai.com/v1/ ") == "https://api.openai.com/v1"
    for bad in ("api.openai.com/v1", "ftp://x/v1", "https://u:p@x/v1", "https://x/v1?a=1", "https://x/v1#f"):
        with pytest.raises(ModelListError):
            check_endpoint(bad)
    monkeypatch.setenv("LLM_ENDPOINT_ALLOWLIST", "api.openai.com")
    assert check_endpoint("https://api.openai.com/v1") == "https://api.openai.com/v1"
    with pytest.raises(ModelListError, match="LLM_ENDPOINT_ALLOWLIST"):
        check_endpoint("https://opencode.ai/zen/v1")


def _factory(handler):
    return lambda: httpx.Client(transport=httpx.MockTransport(handler))


def test_fetch_models_calls_models_with_the_bearer_key():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"data": [{"id": "big-pickle"}, {"id": "grok-code"}]})

    models = fetch_models("https://opencode.ai/zen/v1", KEY, _factory(handler))
    assert [m.id for m in models] == ["big-pickle", "grok-code"]
    assert str(seen[0].url) == "https://opencode.ai/zen/v1/models"
    assert seen[0].headers["Authorization"] == f"Bearer {KEY}"


@pytest.mark.parametrize("status,body,match", [
    (401, {"error": {"message": "bad key sk-leak"}}, "rejected the API key"),
    (404, "<html>nope</html>", "no /models list"),
    (302, "", "redirected"),
    (500, {"error": "boom"}, "answered 500"),
    (200, "not json", "did not answer with JSON"),
])
def test_fetch_models_errors_never_echo_the_response(status, body, match):
    def handler(_request):
        if isinstance(body, dict):
            return httpx.Response(status, json=body, headers={"location": "https://elsewhere.example"})
        return httpx.Response(status, text=body, headers={"location": "https://elsewhere.example"})

    with pytest.raises(ModelListError, match=match) as caught:
        fetch_models("https://gateway.example/v1", KEY, _factory(handler))
    assert "sk-leak" not in str(caught.value) and KEY not in str(caught.value)


def test_fetch_models_caps_the_response_size(monkeypatch):
    monkeypatch.setattr(llm_models, "MAX_BYTES", 100)

    def handler(_request):
        return httpx.Response(200, json={"data": [{"id": f"m{i}"} for i in range(100)]})

    with pytest.raises(ModelListError, match="too large"):
        fetch_models("https://gateway.example/v1", KEY, _factory(handler))


def test_fetch_models_network_error_names_the_host_only():
    def handler(_request):
        raise httpx.ConnectError("boom")

    with pytest.raises(ModelListError, match=r"Could not reach gateway\.example\."):
        fetch_models("https://gateway.example/v1/secret-path", KEY, _factory(handler))


# --------------------------------------------------------------- route


@pytest.fixture
def api(isolated_db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from models.admin_bot_memberships import AdminBotMemberships
    from models.admin_users import AdminUsers
    from models.bots import Bots
    from routes import admin_bot_dashboard
    from services.auth.dependencies import get_admin
    from services.bot_config import set_api_key

    monkeypatch.delenv("LLM_ENDPOINT_ALLOWLIST", raising=False)
    bot = Bots.insert(id=f"bot-{uuid.uuid4().hex[:8]}", slug=f"llm-{uuid.uuid4().hex[:8]}", name="LLM")
    Bots.update_config(bot.id, {"llm": {"model": "m", "api_endpoint": "https://saved.example/v1"}})
    set_api_key(bot.id, "sk-saved")
    current = {}

    def login(role):
        admin = AdminUsers.insert(id=f"adm-{uuid.uuid4().hex[:8]}", email=f"{uuid.uuid4().hex[:8]}@example.com",
                                  is_active=True)
        AdminBotMemberships.grant(id=f"mbr-{uuid.uuid4().hex[:8]}", admin_id=admin.id, bot_id=bot.id, role=role)
        current["admin"] = admin

    calls = []

    def fake_fetch(endpoint, key, client_factory=None):
        calls.append((endpoint, key))
        return [llm_models.ModelInfo("gpt-x")]

    monkeypatch.setattr(llm_models, "fetch_models", fake_fetch)
    app = FastAPI()
    app.include_router(admin_bot_dashboard.router, prefix="/api/admin")
    app.dependency_overrides[get_admin] = lambda: current["admin"]
    yield TestClient(app), bot, login, calls
    # The test DB is shared; a leftover bot endpoint shows up in the boot egress summary.
    from models.bots import Bot

    Bot.delete().where(Bot.id == bot.id).execute()


def test_route_uses_saved_key_only_for_the_saved_endpoint(api):
    client, bot, login, calls = api
    login("owner")
    url = f"/api/admin/bots/{bot.slug}/llm/models"

    r = client.post(url, json={})
    assert r.status_code == 200, r.text
    assert r.json() == {"endpoint_host": "saved.example", "models": [{"id": "gpt-x"}]}
    assert calls[-1] == ("https://saved.example/v1", "sk-saved")

    r = client.post(url, json={"api_endpoint": "https://other.example/v1"})
    assert r.status_code == 400 and "only sent to the endpoint" in r.json()["detail"]

    r = client.post(url, json={"api_endpoint": "https://other.example/v1", "api_key": "sk-typed"})
    assert r.status_code == 200
    assert calls[-1] == ("https://other.example/v1", "sk-typed")
    assert "sk-saved" not in r.text


def test_route_is_for_writers_only(api):
    client, bot, login, calls = api
    login("viewer")
    r = client.post(f"/api/admin/bots/{bot.slug}/llm/models", json={})
    assert r.status_code == 403
    assert calls == []
