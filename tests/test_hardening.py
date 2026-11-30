"""Regression tests for the 2.3.0 hardening pass.

Covers the behaviours that changed during the fix round:
* streaming SSE framing (multi-line data, CRLF, mid-stream errors)
* retry / status-mapping policy
* system-prompt injection preserving tool calls and images
* fail-closed model allowlists
* configuration validation refusing weak admin credentials
* liveness / readiness split
"""
from __future__ import annotations

import base64
import importlib
import os

import pytest

from gateway.protocols.normalize import NImage, NMessage, NRequest, NToolCall
from gateway.protocols.streaming import (
    AnthropicUpstreamStreamParser,
    OpenAIUpstreamStreamParser,
)
from gateway.security import model_allowed


def _basic() -> dict:
    token = base64.b64encode(f"admin:{os.environ['UI_PASSWORD']}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


# ---------------------------------------------------------------------------
# SSE framing
# ---------------------------------------------------------------------------

def test_openai_parser_multiline_data_is_joined_per_sse_spec():
    p = OpenAIUpstreamStreamParser()
    raw = (
        'data: {"choices":[\n'
        'data: {"index":0,"delta":{"content":"joined"}}]}\n\n'
    )
    events = p.parse_raw_sse(raw)
    assert ("text", "joined") in events


def test_openai_parser_reports_error_event():
    p = OpenAIUpstreamStreamParser()
    events = p.parse_raw_sse('data: {"error":{"message":"upstream boom","type":"server_error"}}\n\n')
    assert events and events[0][0] == "error"
    assert "upstream boom" in events[0][1]


def test_anthropic_parser_reports_error_event():
    p = AnthropicUpstreamStreamParser()
    events = p.parse_raw_sse(
        'event: error\ndata: {"type":"error","error":{"type":"api_error","message":"bad key"}}\n\n'
    )
    assert events and events[0][0] == "error"
    assert "bad key" in events[0][1]


def test_crlf_streams_are_split_after_normalization():
    from gateway.upstream import _split_events

    raw = 'data: {"choices":[]}\r\n\r\ndata: [DONE]\r\n\r\n'
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    blocks, rest = _split_events(normalized)
    assert len(blocks) == 2
    assert rest == ""


def test_parser_accepts_concatenated_blocks():
    """Regression: upstream.py passes one block, tests pass many at once."""
    p = OpenAIUpstreamStreamParser()
    raw = (
        'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"b"}}]}\n\n'
        'data: [DONE]\n\n'
    )
    events = p.parse_raw_sse(raw)
    assert ("text", "a") in events
    assert ("text", "b") in events
    assert ("end",) in events


# ---------------------------------------------------------------------------
# retry / status mapping policy
# ---------------------------------------------------------------------------

def test_only_retryable_statuses_trigger_fallback():
    from gateway import api

    for status in (408, 429, 500, 502, 503, 504, 529, None):
        assert api._retryable(status), status
    for status in (400, 401, 403, 404, 413, 422):
        assert not api._retryable(status), status


def test_upstream_auth_errors_are_not_exposed_as_client_401():
    from gateway import api

    assert api._to_client_status(401) == 502
    assert api._to_client_status(403) == 502
    assert api._to_client_status(400) == 400
    assert api._to_client_status(429) == 429
    assert api._to_client_status(None) == 502


# ---------------------------------------------------------------------------
# system prompt injection
# ---------------------------------------------------------------------------

def test_inject_prompts_preserves_tool_calls_and_images(monkeypatch):
    from gateway import api

    monkeypatch.setattr("gateway.sysprompts.build_system_prefix", lambda **kw: "GOV\n")
    nreq = NRequest(model="m", messages=[
        NMessage(role="user", content="look",
                 images=[NImage(b64="aGk=", media_type="image/png")]),
        NMessage(role="assistant",
                 tool_calls=[NToolCall(id="c1", name="f", arguments='{"a":1}')]),
        NMessage(role="tool", content="ok", tool_call_id="c1"),
    ])

    api._inject_prompts(nreq, "m", "k")

    assert nreq.messages[0].role == "system"
    assert nreq.messages[0].content.startswith("GOV")
    assert nreq.messages[1].images and nreq.messages[1].images[0].b64 == "aGk="
    assert nreq.messages[2].tool_calls and nreq.messages[2].tool_calls[0].id == "c1"
    assert nreq.messages[3].tool_call_id == "c1"


def test_inject_prompts_merges_into_existing_system_message(monkeypatch):
    from gateway import api

    monkeypatch.setattr("gateway.sysprompts.build_system_prefix", lambda **kw: "GOV\n")
    nreq = NRequest(model="m", messages=[
        NMessage(role="system", content="client rule"),
        NMessage(role="user", content="hi"),
    ])

    api._inject_prompts(nreq, "m", "k")

    assert len(nreq.messages) == 2          # not prepended
    assert nreq.messages[0].content == "GOV\nclient rule"


def test_inject_prompts_is_a_noop_without_prompts(monkeypatch):
    from gateway import api

    monkeypatch.setattr("gateway.sysprompts.build_system_prefix", lambda **kw: "")
    nreq = NRequest(model="m", messages=[NMessage(role="user", content="hi")])
    api._inject_prompts(nreq, "m", "k")
    assert len(nreq.messages) == 1


# ---------------------------------------------------------------------------
# allowlist
# ---------------------------------------------------------------------------

def test_model_allowlist_fails_closed_on_malformed_policy():
    assert model_allowed({"allowed_models": '["*"]'}, "anything")
    assert model_allowed({"allowed_models": '["a"]'}, "a")
    assert not model_allowed({"allowed_models": '["a"]'}, "b")
    assert not model_allowed({"allowed_models": "not-json"}, "a")
    assert not model_allowed({"allowed_models": '{"a": 1}'}, "a")


# ---------------------------------------------------------------------------
# configuration validation
# ---------------------------------------------------------------------------

def _settings(monkeypatch, **env):
    monkeypatch.setenv("UI_USERNAME", env.pop("user", "admin"))
    monkeypatch.setenv("UI_PASSWORD", env.pop("password", "a-strong-passphrase"))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    import gateway.config as config_mod
    importlib.reload(config_mod)
    return config_mod.Settings()


def test_config_rejects_default_admin_password(monkeypatch):
    s = _settings(monkeypatch, password="admin")
    problems = s.validate()
    assert any("admin/admin" in p for p in problems), problems


def test_config_rejects_short_password(monkeypatch):
    s = _settings(monkeypatch, password="short")
    problems = s.validate()
    assert any("12 characters" in p for p in problems), problems


def test_config_accepts_strong_password(monkeypatch):
    s = _settings(monkeypatch, password="a-strong-passphrase")
    assert s.validate() == []


def test_default_bind_is_loopback(monkeypatch):
    monkeypatch.delenv("GATEWAY_HOST", raising=False)
    import gateway.config as config_mod
    importlib.reload(config_mod)
    assert config_mod.Settings().host == "127.0.0.1"


# ---------------------------------------------------------------------------
# log body privacy
# ---------------------------------------------------------------------------

def test_log_bodies_off_by_default_and_redacted_when_enabled(monkeypatch):
    from gateway import observability
    import gateway.config as config_mod

    class _Off:
        log_bodies = False

    monkeypatch.setattr(config_mod, "get_settings", lambda: _Off())
    assert observability._body_to_store({"model": "x", "api_key": "sk-1"}, 1000) is None

    class _On:
        log_bodies = True

    monkeypatch.setattr(config_mod, "get_settings", lambda: _On())
    stored = observability._body_to_store(
        {"model": "x", "api_key": "sk-1", "messages": [{"content": "hello"}]}, 1000)
    assert stored and "sk-1" not in stored and "redacted" in stored
    assert "hello" in stored


# ---------------------------------------------------------------------------
# liveness / readiness
# ---------------------------------------------------------------------------

def test_liveness_and_readiness_endpoints(client):
    assert client.get("/healthz").json()["status"] == "ok"
    body = client.get("/readyz").json()
    assert body["status"] == "ready"
    assert body["db"] == "ok"


# ---------------------------------------------------------------------------
# secrets at rest
# ---------------------------------------------------------------------------

def test_credentials_are_encrypted_at_rest(client):
    from gateway.db import get_db

    r = client.post("/admin/providers", headers=_basic(), json={
        "name": "SecretStore", "protocol": "openai",
        "api_base": "http://127.0.0.1:9/oo", "api_key": "sk-plain-should-not-persist"})
    pid = r.json()["provider_id"]
    row = get_db().one("SELECT api_key, api_key_enc FROM credentials WHERE provider_id = ?", (pid,))
    assert row["api_key"] == ""
    assert row["api_key_enc"].startswith("v1:")
    assert "sk-plain-should-not-persist" not in row["api_key_enc"]
    # the admin view masks it, and never returns the ciphertext blob
    view = client.get("/admin/providers", headers=_basic()).json()
    cred = [p for p in view if p["provider_id"] == pid][0]["credentials"][0]
    assert cred["has_key"] is True
    assert "api_key_enc" not in cred
    assert "api_key" not in cred


def test_api_keys_are_not_stored_in_plaintext(client):
    from gateway.db import get_db

    r = client.post("/admin/keys", headers=_basic(), json={"name": "plain-check"})
    key = r.json()["api_key"]
    row = get_db().one("SELECT api_key, api_key_hash, key_preview FROM api_keys "
                       "WHERE key_id = ?", (r.json()["key_id"],))
    assert row["api_key"] is None
    assert len(row["api_key_hash"]) == 64          # full HMAC-SHA256 hex
    assert key[:12] in row["key_preview"]
    # and the key still authenticates
    assert client.get("/v1/models", headers={"authorization": f"Bearer {key}"}).status_code == 200


# ---------------------------------------------------------------------------
# admin surface hardening
# ---------------------------------------------------------------------------

def test_admin_csrf_enforced_when_cookie_present(client):
    page = client.get("/ymconsole", auth=("admin", os.environ["UI_PASSWORD"]))
    assert page.status_code == 200
    token = client.cookies.get("gw_csrf")
    assert token

    missing = client.post("/admin/keys", headers=_basic(), json={"name": "csrf-should-block"})
    assert missing.status_code == 403

    ok = client.post("/admin/keys", headers={**_basic(), "X-CSRF-Token": token},
                     json={"name": "csrf-ok"})
    assert ok.status_code == 200, ok.text


def test_metrics_requires_auth_for_non_loopback(client):
    import base64

    assert client.get("/metrics").status_code == 403
    creds = base64.b64encode(f"admin:{os.environ['UI_PASSWORD']}".encode()).decode()
    r = client.get("/metrics", headers={"Authorization": f"Basic {creds}"})
    assert r.status_code == 200
    assert "# TYPE gateway_requests_total counter" in r.text


def test_background_tasks_endpoint(client):
    items = client.get("/admin/tasks", headers=_basic()).json()["items"]
    names = {item["name"] for item in items}
    assert {"log-retention", "usage-refresh", "daily-backup"} <= names
    assert all("last_error" in item and "runs" in item for item in items)


# ---------------------------------------------------------------------------
# budget reservation
# ---------------------------------------------------------------------------

def test_budget_reservation_rejects_overspend(client):
    key = client.post("/admin/keys", headers=_basic(),
                      json={"name": "tiny-budget", "max_budget": 0.000001}).json()["api_key"]
    r = client.post("/v1/chat/completions",
                    headers={"authorization": f"Bearer {key}"},
                    json={"model": "test-model", "max_tokens": 4096,
                          "messages": [{"role": "user", "content": "expensive"}]})
    assert r.status_code == 429, r.text
    assert "Budget" in r.text


# ---------------------------------------------------------------------------
# conversation ownership
# ---------------------------------------------------------------------------

def test_conversation_ids_are_scoped_to_the_calling_key(client):
    owner = client.post("/admin/keys", headers=_basic(), json={"name": "owner"}).json()["api_key"]
    other = client.post("/admin/keys", headers=_basic(), json={"name": "other"}).json()["api_key"]
    conv = "conv-shared-by-attacker"
    a = client.post("/v1/chat/completions",
                    headers={"authorization": f"Bearer {owner}", "X-Conversation-Id": conv},
                    json={"model": "test-model", "messages": [{"role": "user", "content": "mine"}]})
    assert a.headers.get("X-Conversation-Id") == conv

    intruder = client.post("/v1/chat/completions",
                           headers={"authorization": f"Bearer {other}", "X-Conversation-Id": conv},
                           json={"model": "test-model",
                                 "messages": [{"role": "user", "content": "not mine"}]})
    assert intruder.status_code == 200
    assert intruder.headers.get("X-Conversation-Id") is None


# ---------------------------------------------------------------------------
# cache-aware pricing
# ---------------------------------------------------------------------------

def test_compute_cost_prices_cache_tokens_separately():
    from gateway.protocols.normalize import NUsage
    from gateway.providers import compute_cost

    model = {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6,
             "cache_read_input_cost_per_token": 1e-7,
             "cache_write_input_cost_per_token": 3e-6}
    usage = NUsage(prompt_tokens=1000, completion_tokens=100,
                   cache_read_input_tokens=600, cache_creation_input_tokens=100)
    # 300 normal * 1e-6 + 600 * 1e-7 + 100 * 3e-6 + 100 * 2e-6
    expected = 300e-6 + 60e-6 + 300e-6 + 200e-6
    assert abs(compute_cost(model, usage) - expected) < 1e-9


# ---------------------------------------------------------------------------
# outbound URL policy
# ---------------------------------------------------------------------------

def test_outbound_url_policy_blocks_metadata_and_enforces_scheme():
    from gateway.egress import validate_outbound_url

    assert validate_outbound_url("http://169.254.169.254/latest") is not None
    assert validate_outbound_url("ftp://example.com") is not None
    assert validate_outbound_url("http://") is not None
    assert validate_outbound_url("https://api.deepseek.com", allow_private=False) is None
    assert validate_outbound_url("http://127.0.0.1:8080/v1", allow_private=True) is None
    assert validate_outbound_url("http://127.0.0.1:8080/v1", allow_private=False) is not None


def test_provider_creation_rejects_metadata_url(client):
    r = client.post("/admin/providers", headers=_basic(), json={
        "name": "ssrf", "protocol": "openai",
        "api_base": "http://169.254.169.254/latest", "api_key": "x"})
    assert r.status_code == 400
    assert "metadata" in r.text


def test_console_served_at_ymconsole_only(client):
    assert client.get("/ymconsole").status_code == 200
    assert client.get("/admin").status_code == 404            # 页面不再暴露在 /admin
    assert client.get("/ymconsole/").status_code == 404       # 精确匹配,不跳转
