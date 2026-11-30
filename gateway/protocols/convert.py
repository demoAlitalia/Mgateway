"""Wire-format conversion between OpenAI Chat and Anthropic Messages.

Request side :  body -> NRequest            (parse_*)
                NRequest -> body            (render_*)
Response side:  upstream json -> NResponse  (parse_*)
                NResponse -> client json    (render_*)
"""
from __future__ import annotations

import json
import re
import uuid

from .normalize import (
    NImage,
    NMessage,
    NRequest,
    NResponse,
    NTool,
    NToolCall,
    NUsage,
    map_stop_to_anthropic,
    map_stop_to_openai,
)

_DATA_URL_RE = re.compile(r"^data:(?P<mt>[\w./+-]+);base64,(?P<b64>.+)$", re.S)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _join_text(parts: list[str]) -> str:
    return "\n".join(p for p in parts if p)


def _new_tool_id() -> str:
    return f"call_{uuid.uuid4().hex[:24]}"


def _image_from_data_url(url: str) -> NImage | None:
    m = _DATA_URL_RE.match(url)
    if m:
        return NImage(b64=m.group("b64"), media_type=m.group("mt"))
    if url.startswith(("http://", "https://")):
        return NImage(url=url)
    return None


# --------------------------------------------------------------------------
# OpenAI request -> normalized
# --------------------------------------------------------------------------

def parse_openai_request(body: dict) -> NRequest:
    messages: list[NMessage] = []
    for m in body.get("messages") or []:
        role = m.get("role", "user")
        content = m.get("content")
        msg = NMessage(role=role, tool_call_id=m.get("tool_call_id"), name=m.get("name"))
        if isinstance(content, str):
            msg.content = content
        elif isinstance(content, list):
            texts: list[str] = []
            for part in content:
                if not isinstance(part, dict):
                    texts.append(str(part))
                    continue
                ptype = part.get("type")
                if ptype == "text":
                    texts.append(part.get("text", ""))
                elif ptype == "image_url":
                    url = (part.get("image_url") or {}).get("url", "")
                    img = _image_from_data_url(url)
                    if img:
                        msg.images.append(img)
            msg.content = _join_text(texts)
        if role == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                msg.tool_calls.append(
                    NToolCall(
                        id=tc.get("id") or _new_tool_id(),
                        name=fn.get("name", ""),
                        arguments=fn.get("arguments") or "{}",
                    )
                )
        # drop only truly empty entries; keep assistants that carry tool_calls
        if msg.content is None and not msg.tool_calls and role == "assistant":
            continue
        if msg.content is None and role == "tool" and not msg.tool_call_id:
            continue
        messages.append(msg)

    tools = None
    if body.get("tools"):
        tools = []
        for t in body["tools"]:
            fn = t.get("function") or {}
            tools.append(
                NTool(
                    name=fn.get("name", ""),
                    description=fn.get("description"),
                    parameters=fn.get("parameters") or {"type": "object", "properties": {}},
                )
            )

    stop = body.get("stop")
    if isinstance(stop, str):
        stop = [stop]

    return NRequest(
        model=body.get("model", ""),
        messages=messages,
        tools=tools,
        tool_choice=body.get("tool_choice"),
        temperature=body.get("temperature"),
        top_p=body.get("top_p"),
        max_tokens=body.get("max_tokens") or body.get("max_completion_tokens"),
        stop=stop,
        stream=bool(body.get("stream")),
        user=body.get("user"),
        extra={
            k: v
            for k, v in body.items()
            if k
            not in {
                "model", "messages", "tools", "tool_choice", "temperature", "top_p",
                "max_tokens", "max_completion_tokens", "stop", "stream", "user",
                "stream_options", "n", "response_format",
            }
        },
    )


# --------------------------------------------------------------------------
# Anthropic request -> normalized
# --------------------------------------------------------------------------

def parse_anthropic_request(body: dict) -> NRequest:
    messages: list[NMessage] = []

    sys_field = body.get("system")
    if sys_field:
        if isinstance(sys_field, str):
            messages.append(NMessage(role="system", content=sys_field))
        elif isinstance(sys_field, list):
            texts = [b.get("text", "") for b in sys_field if isinstance(b, dict) and b.get("type") == "text"]
            messages.append(NMessage(role="system", content=_join_text(texts)))

    for m in body.get("messages") or []:
        role = m.get("role", "user")
        content = m.get("content")
        if isinstance(content, str):
            messages.append(NMessage(role=role, content=content))
            continue
        # content blocks
        # a single Anthropic message may mix text / tool_use (assistant) or
        # text / tool_result (user); OpenAI needs them split into separate
        # messages, so we emit multiple NMessages in order.
        texts: list[str] = []
        images: list[NImage] = []
        tool_calls: list[NToolCall] = []
        tool_results: list[NMessage] = []
        for b in content or []:
            if not isinstance(b, dict):
                texts.append(str(b))
                continue
            btype = b.get("type")
            if btype == "text":
                texts.append(b.get("text", ""))
            elif btype == "image":
                src = b.get("source") or {}
                if src.get("type") == "base64":
                    images.append(NImage(b64=src.get("data", ""), media_type=src.get("media_type", "image/png")))
                elif src.get("type") == "url":
                    images.append(NImage(url=src.get("url", "")))
            elif btype == "tool_use":
                tool_calls.append(
                    NToolCall(
                        id=b.get("id") or _new_tool_id(),
                        name=b.get("name", ""),
                        arguments=json.dumps(b.get("input") or {}, ensure_ascii=False),
                    )
                )
            elif btype == "tool_result":
                rc = b.get("content")
                if isinstance(rc, str):
                    rtext = rc
                else:
                    rparts = []
                    for rb in rc or []:
                        if isinstance(rb, dict) and rb.get("type") == "text":
                            rparts.append(rb.get("text", ""))
                    rtext = _join_text(rparts)
                if b.get("is_error"):
                    rtext = f"[tool error] {rtext}"
                tool_results.append(NMessage(role="tool", content=rtext, tool_call_id=b.get("tool_use_id")))
        if role == "user":
            if texts or images:
                um = NMessage(role="user", content=_join_text(texts), images=images)
                messages.append(um)
            messages.extend(tool_results)
        else:  # assistant
            am = NMessage(role="assistant", content=_join_text(texts) or None, tool_calls=tool_calls)
            messages.append(am)

    tools = None
    if body.get("tools"):
        tools = []
        for t in body["tools"]:
            if not isinstance(t, dict) or t.get("type") in ("web_search", "computer_use", "code_execution"):
                continue  # server-side tools are not proxied
            tools.append(
                NTool(
                    name=t.get("name", ""),
                    description=t.get("description"),
                    parameters=t.get("input_schema") or {"type": "object", "properties": {}},
                )
            )

    tc = body.get("tool_choice")
    if isinstance(tc, dict):
        ttype = tc.get("type")
        if ttype == "auto":
            tool_choice = "auto"
        elif ttype == "any":
            tool_choice = "required"
        elif ttype == "none":
            tool_choice = "none"
        elif ttype == "tool":
            tool_choice = {"type": "function", "function": {"name": tc.get("name", "")}}
        else:
            tool_choice = None
    else:
        tool_choice = None

    stop_seq = body.get("stop_sequences")

    return NRequest(
        model=body.get("model", ""),
        messages=messages,
        tools=tools if tools else None,
        tool_choice=tool_choice,
        temperature=body.get("temperature"),
        top_p=body.get("top_p"),
        max_tokens=body.get("max_tokens"),
        stop=stop_seq,
        stream=bool(body.get("stream")),
        user=(body.get("metadata") or {}).get("user_id"),
    )


# --------------------------------------------------------------------------
# normalized -> OpenAI upstream request
# --------------------------------------------------------------------------

def render_openai_request(n: NRequest, *, for_upstream: bool = True) -> dict:
    msgs: list[dict] = []
    for m in n.messages:
        if m.role == "system":
            msgs.append({"role": "system", "content": m.content or ""})
        elif m.role == "user":
            if m.images:
                parts: list[dict] = []
                if m.content:
                    parts.append({"type": "text", "text": m.content})
                for img in m.images:
                    if img.b64:
                        url = f"data:{img.media_type};base64,{img.b64}"
                    else:
                        url = img.url or ""
                    parts.append({"type": "image_url", "image_url": {"url": url}})
                msgs.append({"role": "user", "content": parts})
            else:
                msgs.append({"role": "user", "content": m.content or ""})
        elif m.role == "assistant":
            out: dict = {"role": "assistant", "content": m.content}
            if m.tool_calls:
                out["content"] = m.content or None
                out["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.name, "arguments": tc.arguments},
                    }
                    for tc in m.tool_calls
                ]
            msgs.append(out)
        elif m.role == "tool":
            msgs.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content or ""})

    body: dict = {"model": n.model, "messages": msgs}
    if n.tools:
        body["tools"] = [
            {
                "type": "function",
                "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
            }
            for t in n.tools
        ]
        if n.tool_choice is not None:
            body["tool_choice"] = n.tool_choice
    if n.temperature is not None:
        body["temperature"] = n.temperature
    if n.top_p is not None:
        body["top_p"] = n.top_p
    if n.max_tokens is not None:
        body["max_tokens"] = n.max_tokens
    if n.stop:
        body["stop"] = n.stop
    if n.stream:
        body["stream"] = True
        if for_upstream:
            body["stream_options"] = {"include_usage": True}
    if n.user:
        body["user"] = n.user
    body.update(n.extra)
    return body


# --------------------------------------------------------------------------
# normalized -> Anthropic upstream request
# --------------------------------------------------------------------------

def render_anthropic_request(n: NRequest, default_max_tokens: int = 4096) -> dict:
    system_parts: list[str] = []
    out_msgs: list[dict] = []

    for m in n.messages:
        if m.role == "system":
            if m.content:
                system_parts.append(m.content)
            continue
        if m.role == "tool":
            out_msgs.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": m.tool_call_id or "",
                            "content": [{"type": "text", "text": m.content or ""}],
                        }
                    ],
                }
            )
            continue
        blocks: list[dict] = []
        if m.content:
            blocks.append({"type": "text", "text": m.content})
        if m.role == "user":
            for img in m.images:
                if img.b64:
                    blocks.append(
                        {"type": "image", "source": {"type": "base64", "media_type": img.media_type, "data": img.b64}}
                    )
                elif img.url:
                    blocks.append({"type": "image", "source": {"type": "url", "url": img.url}})
        if m.role == "assistant":
            for tc in m.tool_calls:
                try:
                    input_obj = json.loads(tc.arguments) if tc.arguments else {}
                except json.JSONDecodeError:
                    input_obj = {"_raw": tc.arguments}
                blocks.append({"type": "tool_use", "id": tc.id, "name": tc.name, "input": input_obj})
        if not blocks:
            blocks = [{"type": "text", "text": "(ok)"}]
        out_msgs.append({"role": m.role, "content": blocks})

    # Anthropic requires the first message to be a user message.
    if out_msgs and out_msgs[0]["role"] != "user":
        out_msgs.insert(0, {"role": "user", "content": [{"type": "text", "text": "(begin)"}]})

    body: dict = {
        "model": n.model,
        "messages": out_msgs,
        "max_tokens": n.max_tokens or default_max_tokens,
    }
    if system_parts:
        body["system"] = "\n".join(system_parts)
    if n.tools:
        body["tools"] = [
            {"name": t.name, "description": t.description, "input_schema": t.parameters}
            for t in n.tools
        ]
        tc = n.tool_choice
        if tc == "auto":
            body["tool_choice"] = {"type": "auto"}
        elif tc == "required":
            body["tool_choice"] = {"type": "any"}
        elif tc == "none":
            body["tool_choice"] = {"type": "none"}
        elif isinstance(tc, dict) and tc.get("type") == "function":
            body["tool_choice"] = {"type": "tool", "name": (tc.get("function") or {}).get("name", "")}
    if n.temperature is not None:
        body["temperature"] = n.temperature
    if n.top_p is not None:
        body["top_p"] = n.top_p
    if n.stop:
        body["stop_sequences"] = n.stop
    if n.stream:
        body["stream"] = True
    if n.user:
        body.setdefault("metadata", {})["user_id"] = n.user
    return body


# --------------------------------------------------------------------------
# upstream responses -> normalized
# --------------------------------------------------------------------------

def parse_openai_response(obj: dict) -> NResponse:
    choice = (obj.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    resp = NResponse(
        content=msg.get("content"),
        reasoning=msg.get("reasoning_content") or msg.get("reasoning"),
        finish_reason=map_stop_to_openai(choice.get("finish_reason")),
        model=obj.get("model"),
        raw_id=obj.get("id"),
    )
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        resp.tool_calls.append(
            NToolCall(id=tc.get("id") or _new_tool_id(), name=fn.get("name", ""), arguments=fn.get("arguments") or "{}")
        )
    usage = obj.get("usage") or {}
    details = usage.get("prompt_tokens_details") or {}
    cached = int(details.get("cached_tokens") or 0)
    resp.usage = NUsage(
        prompt_tokens=usage.get("prompt_tokens") or 0,
        completion_tokens=usage.get("completion_tokens") or 0,
        cache_read_input_tokens=cached,
        reasoning_tokens=int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0),
    )
    if isinstance(obj.get("timings"), dict):
        resp.timings = obj["timings"]
    if resp.content is None and not resp.tool_calls:
        resp.content = ""
    return resp


def parse_anthropic_response(obj: dict) -> NResponse:
    resp = NResponse(
        finish_reason=map_stop_to_openai(obj.get("stop_reason")),
        model=obj.get("model"),
        raw_id=obj.get("id"),
    )
    texts: list[str] = []
    think: list[str] = []
    for b in obj.get("content") or []:
        btype = b.get("type")
        if btype == "text":
            texts.append(b.get("text", ""))
        elif btype == "thinking":
            think.append(b.get("thinking", ""))
        elif btype == "tool_use":
            resp.tool_calls.append(
                NToolCall(
                    id=b.get("id") or _new_tool_id(),
                    name=b.get("name", ""),
                    arguments=json.dumps(b.get("input") or {}, ensure_ascii=False),
                )
            )
    resp.content = _join_text(texts)
    resp.reasoning = _join_text(think) or None
    usage = obj.get("usage") or {}
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    cache_write = int(usage.get("cache_creation_input_tokens") or 0)
    resp.usage = NUsage(
        # Anthropic's input_tokens excludes cache traffic; normalise to a total.
        prompt_tokens=(usage.get("input_tokens") or 0) + cache_read + cache_write,
        completion_tokens=usage.get("output_tokens") or 0,
        cache_read_input_tokens=cache_read,
        cache_creation_input_tokens=cache_write,
    )
    if isinstance(obj.get("timings"), dict):
        resp.timings = obj["timings"]
    return resp


# --------------------------------------------------------------------------
# normalized -> client responses
# --------------------------------------------------------------------------

def render_openai_response(r: NResponse, request_model: str) -> dict:
    message: dict = {"role": "assistant", "content": r.content}
    if r.reasoning:
        message["reasoning_content"] = r.reasoning
    if r.tool_calls:
        message["content"] = r.content or None
        message["tool_calls"] = [
            {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments}}
            for tc in r.tool_calls
        ]
    return {
        "id": r.raw_id or f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(__import__("time").time()),
        "model": request_model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": r.finish_reason or "stop",
            }
        ],
        "usage": {
            "prompt_tokens": r.usage.prompt_tokens,
            "completion_tokens": r.usage.completion_tokens,
            "total_tokens": r.usage.total_tokens,
        },
    }


def render_anthropic_response(r: NResponse, request_model: str) -> dict:
    blocks: list[dict] = []
    if r.reasoning:
        blocks.append({"type": "thinking", "thinking": r.reasoning})
    if r.content:
        blocks.append({"type": "text", "text": r.content})
    for tc in r.tool_calls:
        try:
            input_obj = json.loads(tc.arguments) if tc.arguments else {}
        except json.JSONDecodeError:
            input_obj = {"_raw": tc.arguments}
        blocks.append({"type": "tool_use", "id": tc.id, "name": tc.name, "input": input_obj})
    return {
        "id": r.raw_id or f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "role": "assistant",
        "model": request_model,
        "content": blocks,
        "stop_reason": map_stop_to_anthropic(r.finish_reason),
        "stop_sequence": None,
        "usage": {
            "input_tokens": r.usage.prompt_tokens,
            "output_tokens": r.usage.completion_tokens,
        },
    }


# --------------------------------------------------------------------------
# client-facing error bodies
# --------------------------------------------------------------------------

def openai_error_body(message: str, err_type: str = "api_error", code: str | int | None = None) -> dict:
    return {"error": {"message": message, "type": err_type, "param": None, "code": code}}


_ANTHROPIC_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    500: "api_error",
    502: "api_error",
    503: "overloaded_error",
    529: "overloaded_error",
}


def error_status_for_anthropic(status: int) -> str:
    return _ANTHROPIC_ERROR_TYPES.get(status, "api_error")


def anthropic_error_body(message: str, status: int) -> dict:
    return {
        "type": "error",
        "error": {"type": error_status_for_anthropic(status), "message": message},
    }
