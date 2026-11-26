"""Conversation context storage (legacy-compatible).

Conversations are opt-in: clients pass ``X-Conversation-Id`` to continue a
thread, or receive a fresh id in the response header.  Text content of both
the user prompt and the assistant answer is recorded for audit purposes.
"""
from __future__ import annotations

import uuid

from .db import get_db, now_iso


def get_or_create_conversation(conversation_id: str | None, key_id: str, model: str) -> str | None:
    """Return the conversation id, or None when the caller does not own it.

    Conversations are per-key: without the ownership check any valid gateway
    key could append messages to somebody else's thread (IDOR).
    """
    db = get_db()
    if conversation_id:
        row = db.one(
            "SELECT conversation_id, key_id FROM conversations WHERE conversation_id = ?",
            (conversation_id,),
        )
        if row:
            if row.get("key_id") and row["key_id"] != key_id:
                return None
            db.execute(
                "UPDATE conversations SET last_accessed = ?, model = ? WHERE conversation_id = ?",
                (now_iso(), model, conversation_id),
            )
            return conversation_id
    conv_id = conversation_id or f"conv_{uuid.uuid4().hex[:16]}"
    db.execute(
        "INSERT OR IGNORE INTO conversations (conversation_id, created_at, last_accessed, message_count, "
        "total_tokens, is_archived, key_id, model) VALUES (?, ?, ?, 0, 0, 0, ?, ?)",
        (conv_id, now_iso(), now_iso(), key_id, model),
    )
    return conv_id


def record_message(conversation_id: str, role: str, content: str, tokens: int, cost: float,
                   model: str, key_id: str) -> None:
    if not conversation_id or not content:
        return
    db = get_db()
    db.execute(
        "INSERT INTO messages (conversation_id, seq, role, content, tokens, cost, model, key_id, created_at) "
        "VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM messages WHERE conversation_id = ?), "
        "?, ?, ?, ?, ?, ?, ?)",
        (conversation_id, conversation_id, role, content, tokens, cost, model, key_id, now_iso()),
    )
    db.execute(
        "UPDATE conversations SET message_count = message_count + 1, total_tokens = total_tokens + ? "
        "WHERE conversation_id = ?",
        (tokens, conversation_id),
    )
