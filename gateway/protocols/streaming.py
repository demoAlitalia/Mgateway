"""Streaming: upstream SSE parsing and client-facing SSE rendering.

Normalized stream events (tuples):
    ("text", delta)                    assistant text delta
    ("reasoning", delta)               chain-of-thought delta
    ("tool_start", index, id, name)    a tool call begins
    ("tool_delta", index, args_delta)  tool arguments JSON delta
    ("usage", prompt, completion, cache_read, cache_write)
                                       token usage report (prompt < 0 = keep)
    ("finish", reason)                 terminal finish reason (openai semantics)

Upstream parsers convert provider SSE into events; client renderers convert
events into protocol-correct SSE lines.
"""
from __future__ import annotations

import json
import time
import uuid

from .normalize import map_stop_to_anthropic, map_stop_to_openai


def sse_data_lines(payload: str) -> str:
    return f"data: {payload}\n\n"


def estimate_tokens(text: str) -> int:
    """CJK-aware token estimate: ~4 ASCII chars/token, ~1 token per non-ASCII char."""
    if not text:
        return 0
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    wide_chars = len(text) - ascii_chars
    return max(1, int(ascii_chars / 4 + wide_chars))


def _error_text(err) -> str:
    """Best-effort human readable text from an upstream error payload."""
    if isinstance(err, dict):
        return str(err.get("message") or err.get("type") or err)[:300]
    return str(err)[:300]


# ==========================================================================
# upstream parsers: provider SSE -> normalized events
# ==========================================================================

class OpenAIUpstreamStreamParser:
    """Parses chat.completion.chunk SSE payloads."""

    def parse_data(self, data: str) -> list[tuple]:
        if data.strip() == "[DONE]":
            return [("end",)]
        try:
            obj = json.loads(data)
        except json.JSONDecodeError:
            return []
        if isinstance(obj, dict) and obj.get("error"):
            return [("error", _error_text(obj["error"]))]
        events: list[tuple] = []
        for choice in obj.get("choices") or []:
            delta = choice.get("delta") or {}
            rc = delta.get("reasoning_content") or delta.get("reasoning")
            if rc:
                events.append(("reasoning", rc))
            if delta.get("content"):
                events.append(("text", delta["content"]))
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                fn = tc.get("function") or {}
                if fn.get("name") or tc.get("id"):
                    events.append(("tool_start", idx, tc.get("id") or "", fn.get("name") or ""))
                if fn.get("arguments"):
                    events.append(("tool_delta", idx, fn["arguments"]))
            fr = choice.get("finish_reason")
            if fr:
                events.append(("finish", map_stop_to_openai(fr)))
        usage = obj.get("usage")
        if usage:
            cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
            events.append(("usage", usage.get("prompt_tokens") or 0,
                           usage.get("completion_tokens") or 0, cached, 0))
        return events

    def parse_raw_sse(self, chunk_text: str) -> list[tuple]:
        """Parse one or more SSE event blocks; multi-line ``data:`` per spec."""
        events: list[tuple] = []
        for block in chunk_text.split("\n\n"):
            data_lines = [
                line[5:].lstrip()
                for line in block.splitlines()
                if line.startswith("data:")
            ]
            if data_lines:
                events.extend(self.parse_data("\n".join(data_lines)))
        return events


class AnthropicUpstreamStreamParser:
    """Parses Anthropic message SSE (event name + JSON data)."""

    def __init__(self) -> None:
        self._tool_index: dict[int, int] = {}  # anthropic block index -> tool slot
        self._next_slot = 0

    def parse_event(self, event: str, data: str) -> list[tuple]:
        try:
            obj = json.loads(data)
        except json.JSONDecodeError:
            return []
        etype = obj.get("type", event)
        events: list[tuple] = []
        if etype == "error" or event == "error":
            return [("error", _error_text(obj.get("error") or obj))]
        if etype == "message_start":
            u = (obj.get("message") or {}).get("usage") or {}
            cache_read = int(u.get("cache_read_input_tokens") or 0)
            cache_write = int(u.get("cache_creation_input_tokens") or 0)
            if u.get("input_tokens"):
                total_in = int(u["input_tokens"]) + cache_read + cache_write
                events.append(("usage", total_in, u.get("output_tokens") or 0,
                               cache_read, cache_write))
        elif etype == "content_block_start":
            block = obj.get("content_block") or {}
            if block.get("type") == "tool_use":
                idx = obj.get("index", 0)
                slot = self._next_slot
                self._next_slot += 1
                self._tool_index[idx] = slot
                events.append(("tool_start", slot, block.get("id") or "", block.get("name") or ""))
        elif etype == "content_block_delta":
            delta = obj.get("delta") or {}
            dtype = delta.get("type")
            idx = obj.get("index", 0)
            if dtype == "text_delta" and delta.get("text"):
                events.append(("text", delta["text"]))
            elif dtype == "thinking_delta" and delta.get("thinking"):
                events.append(("reasoning", delta["thinking"]))
            elif dtype == "input_json_delta" and delta.get("partial_json"):
                slot = self._tool_index.get(idx, 0)
                events.append(("tool_delta", slot, delta["partial_json"]))
        elif etype == "message_delta":
            delta = obj.get("delta") or {}
            if delta.get("stop_reason"):
                events.append(("finish", map_stop_to_openai(delta["stop_reason"])))
            u = obj.get("usage") or {}
            if u.get("output_tokens"):
                events.append(("usage", -1, u["output_tokens"], 0, 0))  # -1: keep prompt tokens
        elif etype == "message_stop":
            events.append(("end",))
        return events

    def parse_raw_sse(self, chunk_text: str) -> list[tuple]:
        events: list[tuple] = []
        for block in chunk_text.split("\n\n"):
            event_name = ""
            data_lines = []
            for line in block.splitlines():
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if data_lines:
                events.extend(self.parse_event(event_name, "\n".join(data_lines)))
        return events


# ==========================================================================
# client renderers: normalized events -> SSE lines
# ==========================================================================

class OpenAIStreamRenderer:
    """Renders events as chat.completion.chunk SSE for OpenAI-protocol clients."""

    def __init__(self, model: str) -> None:
        self.model = model
        self.chunk_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        self.created = int(time.time())
        self._role_sent = False
        self._finish_sent = False
        self._tool_slots: dict[int, int] = {}  # normalized tool slot -> client index
        self.usage: tuple[int, int] | None = None
        self.cache_read_input_tokens = 0
        self.cache_creation_input_tokens = 0
        self._texts: list[str] = []

    def _chunk(self, delta: dict, finish_reason: str | None = None) -> str:
        return sse_data_lines(
            json.dumps(
                {
                    "id": self.chunk_id,
                    "object": "chat.completion.chunk",
                    "created": self.created,
                    "model": self.model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
                },
                ensure_ascii=False,
            )
        )

    def add(self, ev: tuple) -> list[str]:
        kind = ev[0]
        out: list[str] = []
        if kind == "text":
            if not self._role_sent:
                out.append(self._chunk({"role": "assistant", "content": ""}))
                self._role_sent = True
            self._texts.append(ev[1])
            out.append(self._chunk({"content": ev[1]}))
        elif kind == "reasoning":
            if not self._role_sent:
                out.append(self._chunk({"role": "assistant", "content": ""}))
                self._role_sent = True
            out.append(self._chunk({"reasoning_content": ev[1]}))
        elif kind == "tool_start":
            _, slot, call_id, name = ev
            client_idx = self._tool_slots.get(slot, len(self._tool_slots))
            self._tool_slots[slot] = client_idx
            out.append(
                self._chunk(
                    {
                        "tool_calls": [
                            {
                                "index": client_idx,
                                "id": call_id or f"call_{uuid.uuid4().hex[:24]}",
                                "type": "function",
                                "function": {"name": name, "arguments": ""},
                            }
                        ]
                    }
                )
            )
        elif kind == "tool_delta":
            _, slot, args_delta = ev
            client_idx = self._tool_slots.get(slot, 0)
            out.append(
                self._chunk({"tool_calls": [{"index": client_idx, "function": {"arguments": args_delta}}]})
            )
        elif kind == "usage":
            p, c = ev[1], ev[2]
            cache_read = ev[3] if len(ev) > 3 else 0
            cache_write = ev[4] if len(ev) > 4 else 0
            if p < 0:  # incremental output-only update
                prev = self.usage or (0, 0)
                self.usage = (prev[0], c)
            else:
                self.usage = (p, c)
            if cache_read:
                self.cache_read_input_tokens = cache_read
            if cache_write:
                self.cache_creation_input_tokens = cache_write
        elif kind == "finish":
            self._finish_sent = True
            out.append(self._chunk({}, finish_reason=ev[1] or "stop"))
        return out

    def finish(self, finish_reason: str | None = None) -> list[str]:
        out: list[str] = []
        if not self._finish_sent:
            # upstream ended without an explicit finish event
            out.append(self._chunk({}, finish_reason=finish_reason or "stop"))
            self._finish_sent = True
        if self.usage:
            p, c = self.usage
            out.append(
                sse_data_lines(
                    json.dumps(
                        {
                            "id": self.chunk_id,
                            "object": "chat.completion.chunk",
                            "created": self.created,
                            "model": self.model,
                            "choices": [],
                            "usage": {
                                "prompt_tokens": p,
                                "completion_tokens": c,
                                "total_tokens": p + c,
                            },
                        },
                        ensure_ascii=False,
                    )
                )
            )
        elif not self._role_sent:  # empty completion still needs a role chunk
            out.append(self._chunk({"role": "assistant", "content": ""}))
        out.append(sse_data_lines("[DONE]"))
        return out

    @property
    def collected_text(self) -> str:
        return "".join(self._texts)


class AnthropicStreamRenderer:
    """Renders events as Anthropic message SSE for Anthropic-protocol clients."""

    def __init__(self, model: str) -> None:
        self.model = model
        self.msg_id = f"msg_{uuid.uuid4().hex[:24]}"
        self._started = False
        self._block_index = -1
        self._block_type: str | None = None     # text | thinking | tool_use
        self._tool_slots: dict[int, int] = {}   # normalized slot -> block index
        self._tool_blocks: dict[int, dict] = {} # block index -> {"id","name","args"}
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cache_read_input_tokens = 0
        self.cache_creation_input_tokens = 0
        self._texts: list[str] = []

    def _line(self, payload: dict, event: str | None = None) -> str:
        name = event or payload.get("type", "")
        return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    def _message_start(self) -> str:
        return self._line(
            {
                "type": "message_start",
                "message": {
                    "id": self.msg_id,
                    "type": "message",
                    "role": "assistant",
                    "model": self.model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": self.prompt_tokens, "output_tokens": 0},
                },
            }
        )

    def _open_block(self, btype: str, content_block: dict) -> str:
        self._block_index += 1
        self._block_type = btype
        return self._line(
            {"type": "content_block_start", "index": self._block_index, "content_block": content_block}
        )

    def _close_block(self) -> list[str]:
        if self._block_type is None:
            return []
        line = self._line({"type": "content_block_stop", "index": self._block_index})
        self._block_type = None
        return [line]

    def add(self, ev: tuple) -> list[str]:
        kind = ev[0]
        out: list[str] = []
        if not self._started:
            out.append(self._message_start())
            self._started = True
        if kind == "text":
            self._texts.append(ev[1])
            if self._block_type != "text":
                out.extend(self._close_block())
                out.append(self._open_block("text", {"type": "text", "text": ""}))
            out.append(
                self._line(
                    {"type": "content_block_delta", "index": self._block_index,
                     "delta": {"type": "text_delta", "text": ev[1]}}
                )
            )
        elif kind == "reasoning":
            if self._block_type != "thinking":
                out.extend(self._close_block())
                out.append(self._open_block("thinking", {"type": "thinking", "thinking": ""}))
            out.append(
                self._line(
                    {"type": "content_block_delta", "index": self._block_index,
                     "delta": {"type": "thinking_delta", "thinking": ev[1]}}
                )
            )
        elif kind == "tool_start":
            _, slot, call_id, name = ev
            out.extend(self._close_block())
            block = {"id": call_id or f"toolu_{uuid.uuid4().hex[:24]}", "name": name, "args": ""}
            out.append(self._open_block("tool_use", {"type": "tool_use", "id": block["id"], "name": name, "input": {}}))
            self._tool_slots[slot] = self._block_index
            self._tool_blocks[self._block_index] = block
        elif kind == "tool_delta":
            _, slot, args_delta = ev
            bidx = self._tool_slots.get(slot)
            if bidx is not None:
                self._tool_blocks[bidx]["args"] += args_delta
                out.append(
                    self._line(
                        {
                            "type": "content_block_delta",
                            "index": bidx,
                            "delta": {"type": "input_json_delta", "partial_json": args_delta},
                        }
                    )
                )
        elif kind == "usage":
            p, c = ev[1], ev[2]
            if p >= 0:
                self.prompt_tokens = p
            self.completion_tokens = max(self.completion_tokens, c)
            if len(ev) > 3 and ev[3]:
                self.cache_read_input_tokens = ev[3]
            if len(ev) > 4 and ev[4]:
                self.cache_creation_input_tokens = ev[4]
        elif kind == "finish":
            pass  # stop reason is emitted by finish()
        return out

    def finish(self, finish_reason: str | None = None) -> list[str]:
        out: list[str] = []
        if not self._started:
            out.append(self._message_start())
            self._started = True
        out.extend(self._close_block())
        out.append(
            self._line(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": map_stop_to_anthropic(finish_reason), "stop_sequence": None},
                    "usage": {"output_tokens": self.completion_tokens},
                }
            )
        )
        out.append(self._line({"type": "message_stop"}))
        return out

    @property
    def collected_text(self) -> str:
        return "".join(self._texts)
