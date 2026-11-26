"""CCR-style routing rule engine.

Rules are evaluated in priority order; the first matching rule rewrites
the request (typically the model). Each rule may define its own fallback
chain, otherwise the global default fallbacks apply.
"""
from __future__ import annotations

import json
import re

from .db import get_db


def _get_path(obj, path: str):
    """Dot/numeric path lookup: 'messages.0.role' -> obj['messages'][0]['role']."""
    cur = obj
    for part in path.split("."):
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        else:
            return None
    return cur


_OPERATORS = {
    "eq", "ne", "contains", "not_contains", "starts_with", "ends_with",
    "regex", "in", "gt", "lt", "gte", "lte", "exists",
}


def _match_condition(condition: dict, body: dict, headers) -> bool:
    source = (condition.get("source") or "body").lower()
    path = condition.get("path") or ""
    op = (condition.get("operator") or "eq").lower()
    value = condition.get("value")

    if source == "header":
        actual = headers.get(path) if headers else None
    else:
        actual = _get_path(body, path)

    if op == "exists":
        return actual is not None
    if actual is None:
        return False

    try:
        if op == "eq":
            return str(actual) == str(value)
        if op == "ne":
            return str(actual) != str(value)
        if op == "contains":
            return str(value) in str(actual)
        if op == "not_contains":
            return str(value) not in str(actual)
        if op == "starts_with":
            return str(actual).startswith(str(value))
        if op == "ends_with":
            return str(actual).endswith(str(value))
        if op == "regex":
            return re.search(str(value), str(actual)) is not None
        if op == "in":
            allowed = value if isinstance(value, list) else str(value).split(",")
            return str(actual) in [str(a) for a in allowed]
        if op in ("gt", "lt", "gte", "lte"):
            a, b = float(actual), float(value)
            return {"gt": a > b, "lt": a < b, "gte": a >= b, "lte": a <= b}[op]
    except (ValueError, TypeError):
        return False
    return False


def apply_rewrites(body: dict, rewrites: list[dict]) -> None:
    """Mutate `body` according to rewrite ops (CCR-style set_model/set/remove)."""
    for rw in rewrites or []:
        op = (rw.get("op") or "").lower()
        if op == "set_model":
            body["model"] = rw.get("value", "")
        elif op == "set":
            path = rw.get("path") or ""
            if not path:
                continue
            parts = path.split(".")
            cur = body
            for p in parts[:-1]:
                nxt = cur.get(p) if isinstance(cur, dict) else None
                if not isinstance(nxt, (dict, list)):
                    cur[p] = {}
                    cur = cur[p]
                else:
                    cur = nxt
            if isinstance(cur, dict):
                cur[parts[-1]] = rw.get("value")
        elif op == "remove":
            path = rw.get("path") or ""
            parts = path.split(".")
            cur = body
            for p in parts[:-1]:
                if isinstance(cur, dict) and p in cur:
                    cur = cur[p]
                else:
                    cur = None
                    break
            if isinstance(cur, dict):
                cur.pop(parts[-1], None)


class RuleEngine:
    def __init__(self) -> None:
        self._cache: list[dict] | None = None

    def invalidate(self) -> None:
        self._cache = None

    def load_rules(self) -> list[dict]:
        if self._cache is None:
            db = get_db()
            rows = db.query(
                "SELECT * FROM routing_rules WHERE enabled = 1 ORDER BY priority ASC, created_at ASC"
            )
            rules = []
            for r in rows:
                try:
                    r["conditions"] = json.loads(r.pop("conditions_json") or "[]")
                    r["rewrites"] = json.loads(r.pop("rewrites_json") or "[]")
                    r["fallback_models"] = json.loads(r.pop("fallback_models_json") or "[]")
                except json.JSONDecodeError:
                    continue
                rules.append(r)
            self._cache = rules
        return self._cache

    def match(self, body: dict, headers) -> dict | None:
        """Return the first matching rule (and bump its hit counter)."""
        for rule in self.load_rules():
            conds = rule.get("conditions") or []
            if conds and all(_match_condition(c, body, headers) for c in conds):
                db = get_db()
                db.execute("UPDATE routing_rules SET hits = hits + 1 WHERE rule_id = ?", (rule["rule_id"],))
                return rule
        return None


def default_fallbacks() -> list[str]:
    try:
        return list(get_db().get_setting("default_fallbacks", []))
    except Exception:
        return []


def build_fallback_chain(rule: dict | None, requested_model: str, max_hops: int) -> list[str]:
    """requested model -> rule fallbacks -> global default fallbacks (deduped)."""
    chain = [requested_model]
    candidates = list((rule or {}).get("fallback_models") or []) + default_fallbacks()
    for m in candidates:
        if m and m not in chain:
            chain.append(m)
    return chain[: 1 + max_hops]


rule_engine = RuleEngine()
