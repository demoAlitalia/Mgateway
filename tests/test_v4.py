"""Regression tests for the v4.0 merge (runtime capabilities from v3.1.0)."""
from __future__ import annotations

import pytest

from gateway.protocols.normalize import NMessage, NRequest


from conftest import _auth, _basic


# ---------------------------------------------------------------------------
# breaker
# ---------------------------------------------------------------------------

def test_breaker_half_open_and_excludes_rate_limit():
    from gateway import breaker

    breaker.reset()
    # 429 / 401 must NOT count toward the breaker (credential problems)
    for _ in range(20):
        breaker.record_failure("p1", 429)
        breaker.record_failure("p1", 401)
    assert breaker.allow("p1") is True

    # 5xx opens after threshold
    breaker.reset()
    for _ in range(5):
        breaker.record_failure("p2", 503)
    assert breaker.allow("p2") is False  # open
    # cooldown elapse -> half-open single probe allowed
    breaker._OPEN_UNTIL["p2"] = 0.0
    assert breaker.allow("p2") is True   # the probe
    assert breaker.allow("p2") is False  # still half-open, no more
    breaker.record_failure("p2", 500)    # probe fails -> re-open immediately
    assert breaker.allow("p2") is False


# ---------------------------------------------------------------------------
# caches
# ---------------------------------------------------------------------------

def test_ttllru_cache_expiry_and_capacity():
    from gateway.caches import TTLLRUCache

    c = TTLLRUCache("t", max_entries=2, ttl=60.0)
    c.set("a", 1)
    c.set("b", 2)
    assert c.get("a") == 1
    c.set("c", 3)
    assert c.get("a") == 1   # recently used, survives
    assert c.get("b") is None  # evicted

    d = TTLLRUCache("t2", max_entries=10, ttl=0.0)  # disabled
    d.set("x", 1)
    assert d.get("x") is None


# ---------------------------------------------------------------------------
# categories
# ---------------------------------------------------------------------------

def test_categories_inference_and_override():
    from gateway import categories

    assert categories.infer_category("http://127.0.0.1:8080/v1") == "local"
    assert categories.infer_category("http://192.168.1.5") == "local"
    assert categories.infer_category("https://api.deepseek.com") == "cloud"
    model = {"category": "local"}
    provider = {"category": "cloud", "api_base": "https://api.deepseek.com"}
    assert categories.effective_category(model, provider) == "local"
    assert categories.effective_category(None, provider) == "cloud"


# ---------------------------------------------------------------------------
# tokenizer
# ---------------------------------------------------------------------------

def test_tokenizer_counts_tools_and_falls_back():
    from gateway import tokenizer

    n, estimated = tokenizer.count_text("hello world")
    assert n >= 2 and not estimated  # tiktoken is installed in the test venv
    req = NRequest(model="gpt-4o", messages=[
        NMessage(role="user", content="hi"),
        NMessage(role="assistant", tool_calls=[]),
    ])
    total, _ = tokenizer.count_request(req, model="gpt-4o")
    assert total > 3  # includes chat framing


# ---------------------------------------------------------------------------
# cost headers + records + model id with slash
# ---------------------------------------------------------------------------

def test_cost_headers_present_on_chat(client):
    r = client.post("/v1/chat/completions", headers=_auth(), json={
        "model": "test-model", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text
    assert "X-Model" in r.headers
    assert "X-Usage-Tokens" in r.headers
    assert "X-Cost-Usd" in r.headers


def test_key_records_and_csv_endpoints(client):
    key_id = client.get("/admin/keys", headers=_basic()).json()[0]["key_id"]
    r = client.get(f"/admin/keys/{key_id}/records?days=7", headers=_basic())
    assert r.status_code == 200, r.text
    assert "items" in r.json() and "summary" in r.json()
    c = client.get(f"/admin/keys/{key_id}/export.csv", headers=_basic())
    assert c.status_code == 200
    assert c.headers["content-type"].startswith("text/csv")


def test_model_id_with_slash_can_be_edited_and_deleted(client):
    r = client.post("/admin/providers", headers=_basic(), json={
        "name": "slash-prov", "protocol": "openai",
        "api_base": "https://example.com/v1", "api_key": "sk-x"})
    pid = r.json()["provider_id"]
    r = client.post("/admin/models", headers=_basic(), json={
        "model_id": "BAAI/bge-m3", "provider_id": pid, "upstream_model": "bge-m3"})
    assert r.status_code == 200, r.text
    r = client.delete("/admin/models/BAAI/bge-m3", headers=_basic())
    assert r.status_code == 200, r.text
    # query-param form also works
    client.post("/admin/models", headers=_basic(), json={
        "model_id": "a/b/c", "provider_id": pid, "upstream_model": "x"})
    r = client.delete("/admin/models", headers=_basic(), params={"model_id": "a/b/c"})
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# embeddings cache (API-level)
# ---------------------------------------------------------------------------

def test_embeddings_cache_second_call_hits(client):
    h = _auth()
    r1 = client.post("/v1/embeddings", headers=h, json={
        "model": "test-embedding", "input": ["hello", "world"]})
    assert r1.status_code == 200, r1.text
    assert r1.headers.get("X-Cache") != "HIT"
    r2 = client.post("/v1/embeddings", headers=h, json={
        "model": "test-embedding", "input": ["hello", "world"]})
    assert r2.status_code == 200
    assert r2.headers.get("X-Cache") == "HIT"


# ---------------------------------------------------------------------------
# context budget: tool pairing + clamp
# ---------------------------------------------------------------------------

def test_context_drop_oldest_keeps_tool_pairing():
    from gateway import context_budget

    nreq = NRequest(model="m", messages=[
        NMessage(role="system", content="s"),
        NMessage(role="user", content="q1"),
        NMessage(role="assistant", content="a1", tool_calls=[
            type("TC", (), {"id": "c1", "name": "f", "arguments": "{}"})(),
        ]),
        NMessage(role="tool", content="r1", tool_call_id="c1"),
        NMessage(role="user", content="q2"),
    ])
    context_budget._drop_oldest_units(nreq, keep_last=1)
    roles = [m.role for m in nreq.messages]
    # the tool result must not survive its tool_use
    assert "tool" not in roles, roles


def test_context_clamp_only_when_needed():
    from gateway import context_budget

    class S:
        context_max_output = 16384

    req = NRequest(model="m", messages=[NMessage(role="user", content="x")])
    req.max_tokens = 4
    context_budget._clamp_output(req, room=100, settings=S())
    # request fits: a small-but-sane max_tokens is left alone
    assert req.max_tokens == 4


# ---------------------------------------------------------------------------
# Strata monitoring
# ---------------------------------------------------------------------------

def test_strata_monitor_record_and_snapshot():
    from gateway import strata_monitor

    strata_monitor.reset()
    strata_monitor.record_sample(
        "m", prompt_tokens=100, completion_tokens=50,
        timings={"predicted_per_second": 24.0, "prompt_per_second": 2.7},
        latency_ms=2000, n_ctx=13824)
    snap = strata_monitor.snapshot()
    assert snap["latest"]["decode_tps"] == 24.0
    assert snap["latest"]["context_pct"] == round(100 * 150 / 13824, 2)
    assert "cache_hit_tokens" not in snap["latest"]  # 引擎物理资源已移除
    assert snap["agg"]["requests"] == 1


def test_strata_monitor_no_physical_resource_fields():
    from gateway import strata_monitor

    strata_monitor.reset()
    strata_monitor.record_sample("m", prompt_tokens=10, completion_tokens=5,
                                 timings=None, latency_ms=1000, n_ctx=100)
    snap = strata_monitor.snapshot()
    assert set(snap["latest"].keys()) == {
        "ts", "model", "prompt_tokens", "completion_tokens", "context_used",
        "context_pct", "n_ctx", "decode_tps", "prefill_tps"}


def test_strata_decode_tps_fallback_from_latency():
    from gateway import strata_monitor

    strata_monitor.reset()
    strata_monitor.record_sample("m", prompt_tokens=10, completion_tokens=20,
                                 timings=None, latency_ms=1000, n_ctx=1000)
    assert strata_monitor.snapshot()["latest"]["decode_tps"] == 20.0  # 20 tok / 1s


def test_strata_status_endpoint(client):
    r = client.get("/admin/strata/status", headers=_basic())
    assert r.status_code == 200, r.text
    body = r.json()
    assert {"n_ctx", "latest", "agg", "recent"} <= set(body.keys())


def test_parse_openai_response_captures_timings():
    from gateway.protocols.convert import parse_openai_response

    r = parse_openai_response({
        "id": "c", "object": "chat.completion", "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        "timings": {"predicted_per_second": 24.0},
    })
    assert r.timings == {"predicted_per_second": 24.0}
