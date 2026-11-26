"""System prompt injection (governance feature kept from v1).

Prompts live in the legacy `system_prompts` table and are matched by
model ('*' = any) and key ('*' = any); higher priority wins ties and is
prepended later (i.e. appears earlier after sorting).
"""
from __future__ import annotations

from .db import get_db


def build_system_prefix(*, model: str, key_id: str) -> str:
    """Return the governance prefix for this (model, key), or "" if none."""
    rows = get_db().query(
        "SELECT content, priority FROM system_prompts WHERE enabled = 1 "
        "AND (model = ? OR model = '*') AND (key_id = ? OR key_id = '*') "
        "ORDER BY priority DESC, id ASC",
        (model, key_id),
    )
    if not rows:
        return ""
    return "".join(r["content"].rstrip() + "\n" for r in rows)


def inject_system_prompts(messages: list[dict], *, model: str, key_id: str) -> list[dict]:
    """Return messages with matching enabled prompts merged into system slots."""
    injected = build_system_prefix(model=model, key_id=key_id)
    if not injected:
        return messages
    out = [dict(m) for m in messages]
    for i, m in enumerate(out):
        if m.get("role") == "system":
            m["content"] = injected + (m.get("content") or "")
            return out
    # no system message present -> prepend one (openai layout)
    out.insert(0, {"role": "system", "content": injected})
    return out
