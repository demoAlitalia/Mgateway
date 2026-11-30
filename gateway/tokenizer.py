"""Token counting: real tiktoken when available, CJK estimate as fallback.

Ported from v3.1.0 with fixes:
* per-model encoding selection (o200k_base for o-series / gpt-4o; cl100k elsewhere)
* transient failures retry (with a short backoff) instead of one-shot latching
* every estimate is tagged ``estimated=True`` so callers can record the source
"""
from __future__ import annotations

import threading
import time
from functools import lru_cache

from .config import get_settings

_encoding_cache: dict[str, object] = {}
_encoding_lock = threading.Lock()
_fail_until: dict[str, float] = {}


def _load_encoding(name: str):
    now = time.monotonic()
    if name in _fail_until and now < _fail_until[name]:
        return None
    with _encoding_lock:
        enc = _encoding_cache.get(name)
        if enc is not None:
            return enc
        try:
            import tiktoken  # type: ignore

            enc = tiktoken.get_encoding(name)
            _encoding_cache[name] = enc
            return enc
        except Exception:
            # Retry after a short backoff; do not latch for the whole process.
            _fail_until[name] = now + 30.0
            return None


_MODEL_ENCODINGS = {
    "o200k_base": ("gpt-4o", "gpt-4.1", "o1", "o3", "o4", "chatgpt-4o"),
    "cl100k_base": ("gpt-", "text-", "deepseek", "qwen", "glm", "kimi", "moonshot",
                    "claude", "step", "mistral", "llama", "mixtral", "gemma"),
}


@lru_cache(maxsize=64)
def encoding_for_model(model_id: str) -> str:
    for encoding, prefixes in _MODEL_ENCODINGS.items():
        if any(model_id.lower().startswith(p) for p in prefixes):
            return encoding
    return "cl100k_base"


def _fallback_estimate(text: str) -> int:
    if not text:
        return 0
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    wide_chars = len(text) - ascii_chars
    return max(1, int(ascii_chars / 4 + wide_chars))


def count_text(text: str, *, model: str | None = None) -> tuple[int, bool]:
    """Return (tokens, estimated)."""
    settings = get_settings()
    if not settings.tokenizer_enabled:
        return _fallback_estimate(text), True
    encoding_name = encoding_for_model(model or "")
    enc = _load_encoding(encoding_name)
    if enc is None:
        return _fallback_estimate(text), True
    try:
        return len(enc.encode(text, disallowed_special=())), False
    except Exception:
        return _fallback_estimate(text), True


def _content_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
                elif block.get("type") == "image_url":
                    parts.append("[image]")
        return "".join(parts)
    return str(content)


def count_messages(messages, *, model: str | None = None) -> tuple[int, bool]:
    """OpenAI chat-framing approximation: 3 + 4 per message + content tokens."""
    total = 3
    estimated = False
    for m in messages:
        total += 4
        n, est = count_text(_content_text(m.get("content")), model=model)
        total += n
        estimated = estimated or est
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            n, est = count_text(f"{fn.get('name', '')}{fn.get('arguments', '')}", model=model)
            total += n
            estimated = estimated or est
    return total, estimated


def count_request(nreq, *, model: str | None = None) -> tuple[int, bool]:
    """Full request: messages + tool schemas."""
    total, estimated = count_messages(
        [{"role": m.role, "content": m.content, "tool_calls": m.tool_calls}
         for m in nreq.messages], model=model)
    if nreq.tools:
        import json as _json

        n, est = count_text(_json.dumps([{"name": t.name, "description": t.description,
                                          "parameters": t.parameters} for t in nreq.tools],
                                        ensure_ascii=False), model=model)
        total += n
        estimated = estimated or est
    return total, estimated
