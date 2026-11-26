"""Unit tests for protocol conversion (parse/render round trips)."""
from __future__ import annotations

import json

from gateway.protocols import (
    anthropic_error_body,
    map_stop_to_anthropic,
    parse_anthropic_request,
    parse_anthropic_response,
    parse_openai_request,
    parse_openai_response,
    render_anthropic_request,
    render_anthropic_response,
    render_openai_request,
    render_openai_response,
    OpenAIStreamRenderer,
    OpenAIUpstreamStreamParser,
    AnthropicStreamRenderer,
    AnthropicUpstreamStreamParser,
)


def test_openai_request_parse_basic():
    body = {
        "model": "m1",
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "text", "text": "there"}]},
        ],
        "temperature": 0.5,
        "max_tokens": 100,
        "stop": "END",
    }
    n = parse_openai_request(body)
    assert n.model == "m1"
    assert n.messages[0].role == "system"
    assert n.messages[1].content == "hi\nthere"
    assert n.max_tokens == 100
    assert n.stop == ["END"]


def test_openai_roundtrip_tools():
    body = {
        "model": "m1",
        "messages": [
            {"role": "user", "content": "weather?"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_1", "type": "function",
                 "function": {"name": "get_weather", "arguments": '{"city": "BJ"}'}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
        ],
        "tools": [{"type": "function", "function": {
            "name": "get_weather", "description": "d", "parameters": {"type": "object", "properties": {}}}}],
        "tool_choice": "auto",
    }
    n = parse_openai_request(body)
    assert n.messages[1].tool_calls[0].name == "get_weather"
    assert n.messages[2].role == "tool"
    out = render_openai_request(n)
    assert out["messages"][1]["tool_calls"][0]["id"] == "call_1"
    assert out["messages"][2]["tool_call_id"] == "call_1"
    assert out["tools"][0]["function"]["name"] == "get_weather"
    assert out["tool_choice"] == "auto"


def test_openai_image_data_url():
    body = {
        "model": "m1",
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "what is this"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}},
        ]}],
    }
    n = parse_openai_request(body)
    assert n.messages[0].images[0].b64 == "QUJD"
    assert n.messages[0].images[0].media_type == "image/jpeg"
    out = render_openai_request(n)
    assert out["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg")


def test_anthropic_request_parse_blocks():
    body = {
        "model": "claude-x",
        "system": "be nice",
        "max_tokens": 500,
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hello"}, {"type": "image",
              "source": {"type": "base64", "media_type": "image/png", "data": "XYZ"}}]},
            {"role": "assistant", "content": [
                {"type": "text", "text": "let me check"},
                {"type": "tool_use", "id": "toolu_1", "name": "search", "input": {"q": "x"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "found"}]}]},
        ],
        "tools": [{"name": "search", "description": "s", "input_schema": {"type": "object", "properties": {}}}],
        "tool_choice": {"type": "auto"},
        "stop_sequences": ["STOP"],
    }
    n = parse_anthropic_request(body)
    assert n.messages[0].role == "system"
    assert n.messages[1].images[0].b64 == "XYZ"
    assert n.messages[2].tool_calls[0].id == "toolu_1"
    assert n.messages[3].role == "tool" and n.messages[3].content == "found"
    assert n.tool_choice == "auto"
    assert n.stop == ["STOP"]

    out = render_anthropic_request(n)
    assert out["system"] == "be nice"
    assert out["messages"][0]["role"] == "user"
    assert out["messages"][1]["content"][1]["type"] == "tool_use"
    assert out["messages"][2]["content"][0]["type"] == "tool_result"
    assert out["tools"][0]["name"] == "search"
    assert out["tool_choice"] == {"type": "auto"}
    assert out["max_tokens"] == 500


def test_response_rendering_both_protocols():
    obj = {
        "id": "x1", "model": "m",
        "choices": [{"message": {"role": "assistant", "content": "answer"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 4},
    }
    n = parse_openai_response(obj)
    assert n.finish_reason == "stop"
    oai = render_openai_response(n, "m")
    assert oai["choices"][0]["message"]["content"] == "answer"
    assert oai["usage"]["total_tokens"] == 7
    anth = render_anthropic_response(n, "m")
    assert anth["content"][0] == {"type": "text", "text": "answer"}
    assert anth["stop_reason"] == "end_turn"
    assert anth["usage"] == {"input_tokens": 3, "output_tokens": 4}

    # anthropic -> normalized -> openai
    a = parse_anthropic_response({
        "id": "m1", "model": "claude", "stop_reason": "tool_use",
        "content": [{"type": "text", "text": "checking"},
                    {"type": "tool_use", "id": "t1", "name": "f", "input": {"a": 1}}],
        "usage": {"input_tokens": 5, "output_tokens": 6},
    })
    assert a.finish_reason == "tool_calls"
    o = render_openai_response(a, "claude")
    assert o["choices"][0]["finish_reason"] == "tool_calls"
    assert o["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "f"
    assert json.loads(o["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]) == {"a": 1}


def test_error_bodies():
    e = anthropic_error_body("boom", 429)
    assert e["type"] == "error" and e["error"]["type"] == "rate_limit_error"
    assert map_stop_to_anthropic("length") == "max_tokens"


def test_openai_stream_parser_and_renderer():
    p = OpenAIUpstreamStreamParser()
    r = OpenAIStreamRenderer("m")
    raw = (
        'data: {"choices":[{"delta":{"role":"assistant","content":"He"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"y"},"finish_reason":null}]}\n\n'
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
        'data: {"choices":[],"usage":{"prompt_tokens":4,"completion_tokens":2}}\n\n'
        "data: [DONE]\n\n"
    )
    events = p.parse_raw_sse(raw)
    out = []
    for ev in events:
        out.extend(r.add(ev))
    out.extend(r.finish())
    s = "".join(out).replace(" ", "")
    assert '"content":"He"' in s
    assert '"finish_reason":"stop"' in s
    assert '"total_tokens":6' in s
    assert s.strip().endswith('data:[DONE]')
    assert r.collected_text == "Hey"


def test_anthropic_to_openai_stream_conversion():
    p = AnthropicUpstreamStreamParser()
    r = OpenAIStreamRenderer("claude-x")
    raw = (
        'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":9}}}\n\n'
        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n'
        'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )
    events = p.parse_raw_sse(raw)
    parts = []
    for ev in events:
        parts.extend(r.add(ev))
    parts.extend(r.finish())
    s = "".join(parts).replace(" ", "")
    assert '"content":"hi"' in s
    assert '"finish_reason":"stop"' in s
    assert '"prompt_tokens":9' in s


def test_openai_tool_stream_to_anthropic_client():
    p = OpenAIUpstreamStreamParser()
    r = AnthropicStreamRenderer("m")
    raw = (
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"f","arguments":""}}]}}]}\n\n'
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\\"a\\":"}}]}}]}\n\n'
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"1}"}}]}}]}\n\n'
        'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\n'
        "data: [DONE]\n\n"
    )
    events = p.parse_raw_sse(raw)
    parts = []
    for ev in events:
        parts.extend(r.add(ev))
    parts.extend(r.finish("tool_calls"))
    s = "".join(parts).replace(" ", "")
    assert '"type":"tool_use"' in s
    assert '"type":"input_json_delta"' in s
    assert '"stop_reason":"tool_use"' in s
