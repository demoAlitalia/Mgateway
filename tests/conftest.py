"""End-to-end test fixtures: in-process mock upstream (both protocols) + gateway app."""
from __future__ import annotations

import json
import os
import socket
import threading
import time

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

os.environ.setdefault("UI_USERNAME", "admin")
os.environ.setdefault("UI_PASSWORD", "test-admin-pass")


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _extract_text(content) -> str:
    """Robustly pull text out of an anthropic-style content field."""
    if isinstance(content, str):
        return content
    parts = [
        b.get("text", "") for b in (content or [])
        if isinstance(b, dict) and b.get("type") == "text"
    ]
    text = " ".join(p for p in parts if p).strip()
    return text or "(tool result)"


def build_mock_upstream() -> FastAPI:
    app = FastAPI()

    # ---- OpenAI protocol mock -------------------------------------------
    @app.post("/oo/chat/completions")
    async def openai_chat(request: Request):
        body = await request.json()
        if body.get("stream"):
            async def gen():
                chunks = [
                    {"id": "chunk-1", "object": "chat.completion.chunk", "model": body["model"],
                     "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hello "}, "finish_reason": None}]},
                    {"id": "chunk-1", "object": "chat.completion.chunk", "model": body["model"],
                     "choices": [{"index": 0, "delta": {"content": "from mock"}, "finish_reason": None}]},
                    {"id": "chunk-1", "object": "chat.completion.chunk", "model": body["model"],
                     "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                    {"id": "chunk-1", "object": "chat.completion.chunk", "model": body["model"],
                     "choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}},
                ]
                for c in chunks:
                    yield f"data: {json.dumps(c)}\n\n"
                yield "data: [DONE]\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream")
        tool_calls = None
        if body.get("tools") and body.get("force_tool"):
            tool_calls = [
                {"id": "call_mock_1", "type": "function",
                 "function": {"name": "get_weather", "arguments": '{"city": "Beijing"}'}}
            ]
        return JSONResponse({
            "id": "cmpl-mock-1",
            "object": "chat.completion",
            "model": body["model"],
            "choices": [{
                "index": 0,
                "message": {"role": "assistant",
                            "content": None if tool_calls else f"mock-openai reply to: {_extract_text(body['messages'][-1]['content'])}",
                            **({"tool_calls": tool_calls} if tool_calls else {})},
                "finish_reason": "tool_calls" if tool_calls else "stop",
            }],
            "usage": {"prompt_tokens": 21, "completion_tokens": 9, "total_tokens": 30},
        })

    @app.get("/oo/models")
    async def openai_models():
        return {"object": "list", "data": [{"id": "mock-chat"}, {"id": "mock-chat-mini"}]}

    @app.get("/oo/user/balance")
    async def oo_balance():
        return {"is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "88.50",
                                   "granted_balance": "8.50", "topped_up_balance": "80.00"}]}

    @app.post("/oo/embeddings")
    async def openai_embeddings(request: Request):
        body = await request.json()
        inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
        data = [{"object": "embedding", "index": i, "embedding": [0.1, 0.2, 0.3]}
                for i in range(len(inputs))]
        return {"object": "list", "data": data, "model": body["model"],
                "usage": {"prompt_tokens": 7, "total_tokens": 7}}

    @app.post("/laya/v1/judge")
    async def laya_judge(request: Request):
        if request.headers.get("x-api-key") != "sk-laya-test":
            return JSONResponse({"detail": "bad key"}, status_code=401)
        return {"answers": {"demo": {"noul": 0.93}}, "latency_ms": 3.2}

    @app.post("/laya/v1/guard")
    async def laya_guard(request: Request):
        if request.headers.get("x-api-key") != "sk-laya-test":
            return JSONResponse({"detail": "bad key"}, status_code=401)
        return {"answers": {"jailbreak": {"noul": 0.99}, "prompt_injection": {"noul": 0.98}},
                "latency_ms": 2.5}

    @app.get("/oo/plan/usage")
    async def oo_plan_usage():
        return {"data": {"used_tokens": 1234, "token_limit": 10000,
                         "plan_name": "GLM Coding Pro", "reset_at": "2026-10-01"}}


    # ---- Anthropic-compatible gateway without model listing (Xiaomi-style) ----
    @app.get("/anth2/v1/models")
    async def anth2_models():
        return JSONResponse({"error": {"message": "no listing"}}, status_code=404)

    @app.post("/anth2/v1/messages")
    async def anth2_messages(request: Request):
        body = await request.json()
        if body.get("model") != "mimo-x":
            return JSONResponse(
                {"error": {"code": "400", "message": f"Unsupported model {body.get('model')}"}},
                status_code=400)
        return JSONResponse({"id": "m1", "type": "message", "role": "assistant", "model": "mimo-x",
                             "content": [{"type": "text", "text": "pong"}], "stop_reason": "end_turn",
                             "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}})

    # ---- Anthropic protocol mock ----------------------------------------

    @app.post("/anth/v1/messages")
    async def anthropic_messages(request: Request):
        body = await request.json()
        if body.get("stream"):
            async def gen():
                events = [
                    ("message_start", {"type": "message_start", "message": {
                        "id": "msg_mock", "type": "message", "role": "assistant", "model": body["model"],
                        "content": [], "usage": {"input_tokens": 15, "output_tokens": 0}}}),
                    ("content_block_start", {"type": "content_block_start", "index": 0,
                                             "content_block": {"type": "text", "text": ""}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                             "delta": {"type": "text_delta", "text": "Bonjour "}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                             "delta": {"type": "text_delta", "text": "from anthropic mock"}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("message_delta", {"type": "message_delta",
                                       "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                       "usage": {"output_tokens": 7}}),
                    ("message_stop", {"type": "message_stop"}),
                ]
                for name, payload in events:
                    yield f"event: {name}\ndata: {json.dumps(payload)}\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream")
        text = _extract_text(body["messages"][-1].get("content"))
        return JSONResponse({
            "id": "msg_mock_1",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [{"type": "text", "text": f"anthropic mock reply to: {text}"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 18, "output_tokens": 11},
        })

    @app.post("/anth/v1/messages/count_tokens")
    async def anth_count_tokens(request: Request):
        return {"input_tokens": 42}

    return app


@pytest.fixture(scope="session")
def mock_base_url():
    port = _free_port()
    app = build_mock_upstream()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            import httpx
            httpx.get(f"{base}/openapi.json", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    yield base
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture()
def client(tmp_path, mock_base_url):
    """Gateway TestClient with a fresh DB and a pre-seeded provider catalogue."""
    db_path = tmp_path / "test_gateway.db"
    os.environ["GATEWAY_DB"] = str(db_path)
    os.environ["LAYA_URL"] = mock_base_url + "/laya"
    os.environ["LAYA_API_KEY"] = "sk-laya-test"
    # fresh imports so globals reset per test
    import importlib
    import sys
    for mod in list(sys.modules):
        if mod.startswith("gateway"):
            del sys.modules[mod]
    import gateway.config as config_mod
    importlib.reload(config_mod)
    import gateway.db as db_mod
    importlib.reload(db_mod)
    import gateway.routing as routing_mod
    importlib.reload(routing_mod)
    import gateway.server as server_mod
    importlib.reload(server_mod)

    from fastapi.testclient import TestClient
    client = TestClient(server_mod.app)
    _seed(client, mock_base_url)
    yield client


ADMIN = ("admin", os.environ["UI_PASSWORD"])
CLIENT_KEY = ""


def _basic():
    import base64
    token = base64.b64encode(f"{ADMIN[0]}:{ADMIN[1]}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _auth():
    return {"Authorization": f"Bearer {CLIENT_KEY}"}


def _seed(client, mock_base_url):
    global CLIENT_KEY
    r = client.post("/admin/providers", headers=_basic(), json={
        "name": "MockOpenAI", "protocol": "openai", "api_base": f"{mock_base_url}/oo",
        "api_key": "sk-mock-oo", "credential_label": "primary",
    })
    assert r.status_code == 200, r.text
    pid_oo = r.json()["provider_id"]
    r = client.post("/admin/models", headers=_basic(), json={
        "model_id": "test-model", "provider_id": pid_oo, "upstream_model": "mock-chat",
        "input_cost_per_token": 1e-7, "output_cost_per_token": 3e-7,
    })
    assert r.status_code == 200, r.text
    r = client.post("/admin/models", headers=_basic(), json={
        "model_id": "test-embedding", "provider_id": pid_oo, "upstream_model": "mock-embedding",
        "input_cost_per_token": 1e-7,
    })
    assert r.status_code == 200, r.text

    r = client.post("/admin/providers", headers=_basic(), json={
        "name": "MockAnthropic", "protocol": "anthropic", "api_base": f"{mock_base_url}/anth",
        "api_key": "sk-mock-anth",
    })
    assert r.status_code == 200, r.text
    pid_anth = r.json()["provider_id"]
    r = client.post("/admin/models", headers=_basic(), json={
        "model_id": "claude-mock", "provider_id": pid_anth, "upstream_model": "claude-mock-1",
    })
    assert r.status_code == 200, r.text

    # probe override so the balance probe has a vendor-shaped endpoint in tests
    r = client.put(f"/admin/providers/{pid_oo}/probe-config", headers=_basic(), json={
        "path": "/oo/user/balance",
        "mapping": {"balance": "balance_infos.0.total_balance",
                    "currency": "balance_infos.0.currency",
                    "granted": "balance_infos.0.granted_balance"}})
    assert r.status_code == 200, r.text

    # a deliberately broken provider for fallback tests
    r = client.post("/admin/providers", headers=_basic(), json={
        "name": "Broken", "protocol": "openai", "api_base": "http://127.0.0.1:9/nope",
        "api_key": "sk-broken",
    })
    pid_bad = r.json()["provider_id"]
    r = client.post("/admin/models", headers=_basic(), json={
        "model_id": "broken-model", "provider_id": pid_bad, "upstream_model": "whatever",
    })
    assert r.status_code == 200, r.text

    # gateway key for clients
    r = client.post("/admin/keys", headers=_basic(), json={"name": "tester", "rate_limit_rpm": 1000})
    CLIENT_KEY = r.json()["api_key"]
