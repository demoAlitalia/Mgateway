"""Unified model API endpoints.

POST /v1/chat/completions  (OpenAI-protocol clients)
POST /v1/messages          (Anthropic-protocol clients)
GET  /v1/models            (model listing)

Pipeline: auth -> rate limit -> budget -> parse -> route (rewrite) ->
fallback chain -> credential pool -> upstream (either protocol) ->
render in the client's protocol -> observability.
"""
from __future__ import annotations

import hashlib
import json
import random
import uuid
import time
import httpx

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from . import breaker, context_budget, metrics, observability, providers, strata_monitor, tokenizer
from .caches import TTLLRUCache
from .config import get_settings
from .db import get_db
from .conversation import get_or_create_conversation, record_message
from .protocols import (
    NMessage,
    NUsage,
    OpenAIStreamRenderer,
    AnthropicStreamRenderer,
    anthropic_error_body,
    estimate_tokens,
    openai_error_body,
    parse_anthropic_request,
    parse_anthropic_response,
    parse_openai_request,
    parse_openai_response,
    render_anthropic_request,
    render_anthropic_response,
    render_openai_request,
    render_openai_response,
)
from .ratelimit import check_rate_limit, check_tpm, record_tokens
from .routing import apply_rewrites, build_fallback_chain, rule_engine
from .security import (
    authenticate,
    check_budget,
    check_model_allowed,
    estimate_cost,
    release_budget,
    reserve_budget,
)
import asyncio

import anyio

from .security import model_allowed
from .upstream import UpstreamError, build_headers, call_upstream, get_client, stream_upstream

router = APIRouter()

_guard_cache: TTLLRUCache | None = None
_embed_cache: TTLLRUCache | None = None


def _get_guard_cache() -> TTLLRUCache:
    global _guard_cache
    if _guard_cache is None:
        st = get_settings()
        _guard_cache = TTLLRUCache("guard", st.guard_cache_size, st.guard_cache_ttl,
                                   metrics.GUARD_CACHE_HITS)
    return _guard_cache


def _get_embed_cache() -> TTLLRUCache:
    global _embed_cache
    if _embed_cache is None:
        st = get_settings()
        _embed_cache = TTLLRUCache("embed", st.embed_cache_size, st.embed_cache_ttl,
                                   metrics.EMBED_CACHE_HITS)
    return _embed_cache


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

# Upstream statuses that are worth retrying on another model/credential.
# Everything else (400/404/413/422 = the caller's request is wrong) is final:
# replaying it across every provider only burns quota and latency.
RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}


def _retryable(status: int | None) -> bool:
    return status is None or status in RETRYABLE_STATUS


def _to_client_status(status: int | None) -> int:
    """Map an upstream status onto the status the client should see.

    Upstream 401/403 means *our* credential is bad - the client's gateway key
    is fine, so surfacing 401 would make SDKs think their key expired.
    """
    if status is None:
        return 502
    if status in (401, 403):
        return 502
    if status in (400, 404, 413, 422, 429):
        return status
    if status == 504:
        return 504
    return 502


def _error(protocol: str, status: int, message: str,
           headers: dict | None = None) -> JSONResponse:
    if protocol == "anthropic":
        return JSONResponse(anthropic_error_body(message, status), status_code=status,
                            headers=headers)
    err_type = {
        400: "invalid_request_error",
        401: "authentication_error",
        403: "permission_error",
        404: "not_found_error",
        413: "invalid_request_error",
        429: "rate_limit_error",
        502: "api_error",
        504: "api_error",
    }.get(status, "api_error")
    return JSONResponse(openai_error_body(message, err_type), status_code=status,
                        headers=headers)


def _http_error(protocol: str, exc: HTTPException) -> JSONResponse:
    return _error(protocol, exc.status_code, str(exc.detail))


def _inject_prompts(nreq, model: str, key_id: str) -> None:
    """Merge the governance prefix into the message list, in place.

    Must never rebuild messages: tool_calls / tool_call_id / images / name
    live on NMessage and a dict round-trip silently drops them.
    """
    from .sysprompts import build_system_prefix

    prefix = build_system_prefix(model=model, key_id=key_id)
    if not prefix:
        return
    for m in nreq.messages:
        if m.role == "system":
            m.content = prefix + (m.content or "")
            return
    nreq.messages.insert(0, NMessage(role="system", content=prefix))


async def _backoff(retries_done: int) -> None:
    """Exponential backoff with +/-25% jitter between retryable failures."""
    st = get_settings()
    if st.retry_base_ms <= 0:
        return
    delay = min(st.retry_max_ms, st.retry_base_ms * (2 ** max(0, retries_done - 1))) / 1000.0
    jitter = delay * 0.25 * (2 * random.random() - 1)
    await asyncio.sleep(max(0.0, delay + jitter))


def _cost_headers(resolved: str, usage, cost: float, key_rec: dict) -> dict:
    """X-Model / X-Usage-Tokens / X-Cost-Usd / X-Budget-Remaining-Usd."""
    h = {
        "X-Model": resolved,
        "X-Usage-Tokens": str(int(getattr(usage, "total_tokens", 0) or 0)),
        "X-Cost-Usd": f"{cost:.8f}",
    }
    if key_rec.get("max_budget") is not None:
        spent = (key_rec.get("total_spend") or 0) + cost
        h["X-Budget-Remaining-Usd"] = f"{max(0.0, key_rec['max_budget'] - spent):.8f}"
    return h


def _observe(protocol: str, model: str, provider: str | None, status: str,
             latency_s: float, usage=None, cost: float = 0.0) -> None:
    metrics.record_request(protocol, model, provider, status, latency_s)
    if usage is not None:
        metrics.TOKENS.inc({"direction": "prompt"}, getattr(usage, "prompt_tokens", 0) or 0)
        metrics.TOKENS.inc({"direction": "completion"}, getattr(usage, "completion_tokens", 0) or 0)
    if cost:
        metrics.COST.inc({"model": model or ""}, cost)


def _estimate_prompt_tokens(nreq) -> int:
    try:
        n, _estimated = tokenizer.count_request(nreq, model=getattr(nreq, "model", None))
        if n > 0:
            return n
    except Exception:
        pass
    total = sum(len(m.content or "") for m in nreq.messages)
    return max(1, total // 4)


def _last_user_text(nreq) -> str:
    for m in reversed(nreq.messages):
        if m.role == "user" and m.content:
            return m.content
    return ""


def _extract_state_text(body: dict) -> str:
    """Last user text from either protocol's raw body (for guard pre-filter)."""
    for m in reversed(body.get("messages") or []):
        c = m.get("content")
        if isinstance(c, str) and c.strip():
            return c
        if isinstance(c, list):
            t = " ".join(b.get("text", "") for b in c
                         if isinstance(b, dict) and b.get("type") == "text").strip()
            if t:
                return t
    return ""


# ---------------------------------------------------------------------------
# model listing
# ---------------------------------------------------------------------------

@router.get("/models")
@router.get("/v1/models")
async def list_models(request: Request):
    """Public model listing (names only).

    Many client apps fetch the model list before sending credentials, so this
    endpoint is auth-free by design; actual model calls still require a key.
    Includes Anthropic-style fields so both SDK families can consume it.
    """
    data = [
        {
            "id": m["model_id"],
            "object": "model",
            "type": "model",
            "display_name": m["model_id"],
            "created": 0,
            "owned_by": m["provider_id"],
        }
        for m in providers.list_models(enabled_only=True)
    ]
    return {"object": "list", "data": data}


# ---------------------------------------------------------------------------
# main pipeline
# ---------------------------------------------------------------------------

async def handle_chat(request: Request, body: dict, protocol: str):
    key_rec = {}
    try:
        key_rec = authenticate(request)
    except HTTPException as exc:
        return _http_error(protocol, exc)

    key_id = key_rec["key_id"]
    request_id = getattr(request.state, "request_id", None) or str(uuid.uuid4())
    settings = get_settings()
    requested_model = body.get("model") or ""
    if not requested_model:
        return _error(protocol, 400, "'model' is required")
    try:
        check_model_allowed(key_rec, requested_model)
        check_budget(key_rec)
        check_rate_limit(key_id, key_rec.get("rate_limit_rpm"), None)
        check_tpm(key_id, key_rec.get("rate_limit_tpm"))
    except HTTPException as exc:
        return _http_error(protocol, exc)

    # --- optional guardrails pre-filter (Laya, configurable in console) ----
    if get_db().get_setting("guard_prefilter", False):
        state_text = _extract_state_text(body)
        if state_text:
            try:
                from .laya_client import laya_request, LayaError

                cache = _get_guard_cache()
                cache_key = hashlib.sha256(state_text.encode("utf-8")).hexdigest()
                ans = cache.get(cache_key)
                if ans is None:
                    g = await laya_request("/v1/guard", {"state": state_text}, timeout=10)
                    ans = g.get("answers") or {}
                    cache.set(cache_key, ans)
                else:
                    cache.hit()
                j = float((ans.get("jailbreak") or {}).get("noul") or 0)
                pi = float((ans.get("prompt_injection") or {}).get("noul") or 0)
                thr = float(get_db().get_setting("guard_threshold", 0.85))
                if max(j, pi) >= thr:
                    observability.write_request_log(
                        request_id=request_id, key_id=key_id, protocol="guard-prefilter",
                        requested_model=requested_model, resolved_model=requested_model,
                        provider_id="laya", credential_id=None,
                        status="error", status_code=400, latency_ms=0,
                        prompt_tokens=0, completion_tokens=0, cost=0.0,
                        error=f"blocked by guard pre-filter (jailbreak={j}, injection={pi}, thr={thr})",
                        rule_trail=["guard-prefilter"], request_body=body,
                        response_body={"jailbreak": j, "prompt_injection": pi},
                        body_limit=settings.log_body_limit)
                    return _error(protocol, 400,
                                  f"请求被护栏拦截(jailbreak={j}, prompt_injection={pi});"
                                  f"如属误判请联系管理员调整阈值")
            except LayaError:
                pass  # fail-open: decision engine unavailable does not block traffic

    # --- parse into normalized request ------------------------------------
    nreq = parse_openai_request(body) if protocol == "openai" else parse_anthropic_request(body)

    # --- routing rules (may rewrite the model / params) --------------------
    trail: list[str] = []
    rule = rule_engine.match(body, request.headers)
    if rule:
        rewrites_body = {
            "model": nreq.model,
            "max_tokens": nreq.max_tokens,
            "temperature": nreq.temperature,
            "top_p": nreq.top_p,
            "stop": nreq.stop,
        }
        apply_rewrites(rewrites_body, rule.get("rewrites"))
        nreq.model = rewrites_body.get("model", nreq.model)
        nreq.max_tokens = rewrites_body.get("max_tokens", nreq.max_tokens)
        nreq.temperature = rewrites_body.get("temperature", nreq.temperature)
        nreq.top_p = rewrites_body.get("top_p", nreq.top_p)
        nreq.stop = rewrites_body.get("stop", nreq.stop)
        if nreq.model != requested_model:
            trail.append(f"rule:{rule['name']} -> model={nreq.model}")
            try:
                check_model_allowed(key_rec, nreq.model)
            except HTTPException as exc:
                return _http_error(protocol, exc)

    chain = build_fallback_chain(rule, nreq.model, settings.max_fallback_hops)
    if len(chain) > 1:
        trail.append(f"fallback chain: {' -> '.join(chain)}")

    # --- built-in last-resort fallback ("纯回退兜底") -----------------------
    # When nothing else is configured, automatically try every other enabled
    # model so a dead/deleted upstream never hard-fails traffic.
    # 只允许路由到该 Key 白名单内的模型：回退不得成为绕过 allowed_models 的通道。
    filtered = [m for m in chain if model_allowed(key_rec, m)]
    if len(filtered) != len(chain):
        trail.append(f"allowlist dropped {len(chain) - len(filtered)} model(s)")
    chain = filtered

    # last-resort fallback: off by default, capped and still allowlist-filtered
    if get_db().get_setting("auto_fallback", False):
        tried = set(chain)
        extra = [m["model_id"] for m in providers.list_models(enabled_only=True)
                 if m["model_id"] not in tried and model_allowed(key_rec, m["model_id"])]
        budget = max(0, settings.auto_fallback_max)
        if extra and budget:
            take = extra[:budget]
            chain += take
            trail.append(f"auto-fallback: {', '.join(take)}")

    # --- context budget: keep the request inside the model window -----------
    ctx_headers: dict[str, str] = {}
    if settings.context_budget and chain:
        budget_model = None
        budget_provider = None
        for cid in chain:
            budget_model = providers.get_model(cid)
            if budget_model:
                budget_provider = providers.get_provider(budget_model["provider_id"])
                break
        if budget_model:
            try:
                ctx = await context_budget.enforce_budget(
                    nreq, model_id=budget_model["model_id"], provider=budget_provider)
                if ctx is not None:
                    ctx_headers = ctx.headers()
                    if ctx.trimmed:
                        trail.append(f"context-budget: {ctx.strategy} {ctx.used}/{ctx.limit}")
            except HTTPException:
                raise
            except Exception:
                pass  # budget failure must never take the gateway down

    # --- conversation bookkeeping (opt-in via header) -----------------------
    conv_id = request.headers.get("x-conversation-id") or None
    if conv_id:
        conv_id = get_or_create_conversation(conv_id, key_id, nreq.model)
        user_text = _last_user_text(nreq)
        if user_text:
            record_message(conv_id, "user", user_text, 0, 0.0, nreq.model, key_id)

    # --- budget reservation (atomic; prevents concurrent overspend) ---------
    reserve_amount = 0.0
    if key_rec.get("max_budget") is not None:
        budget_model = None
        for candidate in chain:
            budget_model = providers.get_model(candidate)
            if budget_model:
                break
        max_out = min(nreq.max_tokens or settings.default_max_tokens, 8192)
        reserve_amount = estimate_cost(budget_model, _estimate_prompt_tokens(nreq), max_out)
        if not reserve_budget(key_id, reserve_amount):
            return _error(protocol, 429, "Budget exhausted for this API key",
                          headers={"Retry-After": "60"})

    # --- upstream attempts ---------------------------------------------------
    client = get_client()          # process-wide pool; never closed per request
    started = time.monotonic()

    try:
        if nreq.stream:
            # Only the "time to first event" is bounded here; the stream body
            # itself is governed by the upstream read timeout.
            return await asyncio.wait_for(
                _stream_pipeline(
                    client, request, body, nreq, chain, trail, protocol, key_rec,
                    request_id, requested_model, conv_id, started, reserve_amount,
                    ctx_headers,
                ),
                timeout=settings.request_deadline,
            )
        return await asyncio.wait_for(
            _nonstream_pipeline(
                client, request, body, nreq, chain, trail, protocol, key_rec,
                request_id, requested_model, conv_id, started, reserve_amount,
                ctx_headers,
            ),
            timeout=settings.request_deadline,
        )
    except asyncio.TimeoutError:
        release_budget(key_id, reserve_amount)
        latency_ms = (time.monotonic() - started) * 1000
        msg = f"gateway request deadline exceeded ({settings.request_deadline}s)"
        observability.write_request_log(
            request_id=request_id, key_id=key_rec["key_id"], protocol=protocol,
            requested_model=requested_model, resolved_model=nreq.model,
            provider_id=None, credential_id=None,
            status="error", status_code=504, latency_ms=latency_ms,
            prompt_tokens=0, completion_tokens=0, cost=0.0,
            error=msg, rule_trail=trail,
            request_body=body, response_body=None,
            body_limit=settings.log_body_limit,
        )
        return _error(protocol, 504, msg)


MAX_ATTEMPTS_TOTAL = 6  # fallback ceiling if GATEWAY_MAX_ATTEMPTS is unset


async def _attempt_loop(client, nreq, chain, trail, key_rec):
    """Yield (model_row, provider, credential) in a deterministic order.

    Each credential is tried at most once per request (an exclude set is
    threaded through), and the total number of upstream calls is capped so a
    bad request cannot be replayed across every provider.
    """
    attempted: set[str] = set()
    attempts = 0
    max_attempts = max(1, get_settings().max_attempts)
    for model_id in chain:
        mrow = providers.get_model(model_id)
        if mrow is None:
            trail.append(f"skip:{model_id} (unregistered)")
            continue
        provider = providers.get_provider(mrow["provider_id"])
        if provider is None or not provider.get("enabled"):
            trail.append(f"skip:{model_id} (provider disabled)")
            continue
        if not breaker.allow(provider["provider_id"]):
            trail.append(f"skip:{model_id} (circuit open)")
            continue
        creds = providers.ordered_credentials(
            provider["provider_id"], exclude=attempted,
            limit=get_settings().max_credential_attempts,
        )
        if not creds:
            # transient-cooldown probe: single-key providers need not be
            # hard-down for the whole 5xx cooldown window.
            creds = providers.ordered_credentials(
                provider["provider_id"], exclude=attempted, limit=1, probe=True)
            if creds:
                trail.append(f"probe:{model_id} (transient cooldown)")
            else:
                trail.append(f"skip:{model_id} (no available credential)")
                continue
        for cred in creds:
            if attempts >= max_attempts:
                trail.append("attempt budget exhausted")
                return
            attempted.add(cred["credential_id"])
            attempts += 1
            yield mrow, provider, cred


async def _nonstream_pipeline(
    client, request, body, nreq, chain, trail, protocol, key_rec,
    request_id, requested_model, conv_id, started, reserve_amount=0.0,
    ctx_headers: dict[str, str] | None = None,
):
    settings = get_settings()
    key_id = key_rec["key_id"]
    last_error: UpstreamError | None = None
    orig_msgs = list(nreq.messages)
    attempts_so_far = 0

    async for mrow, provider, cred in _attempt_loop(client, nreq, chain, trail, key_rec):
        nreq.messages = list(orig_msgs)
        nreq.model = mrow["upstream_model"]
        _inject_prompts(nreq, mrow["model_id"], key_id)
        nreq.stream = False
        upstream_started = time.monotonic()
        try:
            nresp = await call_upstream(
                client,
                api_base=provider["api_base"],
                protocol=provider["protocol"],
                api_key=cred["api_key"],
                nreq=nreq,
                default_max_tokens=mrow.get("max_tokens") or settings.default_max_tokens,
            )
        except UpstreamError as exc:
            last_error = exc
            metrics.record_upstream(provider["provider_id"], provider["protocol"],
                                    time.monotonic() - upstream_started, exc.status_code)
            breaker.record_failure(provider["provider_id"], exc.status_code)
            providers.report_credential_result(cred["credential_id"], success=False, status_code=exc.status_code)
            trail.append(f"fail:{mrow['model_id']}@{provider['provider_id']} "
                         f"cred:{cred.get('label')} HTTP {exc.status_code}")
            if not _retryable(exc.status_code):
                # The request itself is wrong (bad params, unknown model...).
                # Replaying it on every other provider only burns quota.
                trail.append("non-retryable upstream error: stopping fallback")
                break
            metrics.FALLBACK_HOPS.inc({"protocol": protocol})
            await _backoff(attempts_so_far)
            attempts_so_far += 1
            continue
        breaker.record_success(provider["provider_id"])
        providers.report_credential_result(cred["credential_id"], success=True)
        metrics.record_upstream(provider["provider_id"], provider["protocol"],
                                time.monotonic() - upstream_started, 200)

        latency_ms = (time.monotonic() - started) * 1000
        if nresp.usage.prompt_tokens == 0:
            nresp.usage.prompt_tokens = _estimate_prompt_tokens(nreq)
        if nresp.usage.completion_tokens == 0:
            nresp.usage.completion_tokens = nresp.usage.completion_tokens or estimate_tokens(nresp.content or "")
        cost = providers.compute_cost(mrow, nresp.usage)
        resolved = mrow["model_id"]

        if protocol == "openai":
            out_body = render_openai_response(nresp, requested_model)
        else:
            out_body = render_anthropic_response(nresp, requested_model)

        record_tokens(key_id, nresp.usage.total_tokens, key_rec.get("rate_limit_tpm"))
        providers.credit_credential_usage(cred["credential_id"], nresp.usage.total_tokens, cost)
        observability.charge_key(key_id, cost, reserved=reserve_amount)
        _observe(protocol, resolved, provider["provider_id"], "success",
                 latency_ms / 1000, nresp.usage, cost)
        try:
            from .categories import effective_category

            cat = effective_category(mrow, provider)
            metrics.CATEGORY_REQUESTS.inc({"category": cat})
            if cat == "local":
                strata_monitor.record_sample(
                    resolved, prompt_tokens=nresp.usage.prompt_tokens,
                    completion_tokens=nresp.usage.completion_tokens,
                    timings=nresp.timings, latency_ms=latency_ms,
                    n_ctx=strata_monitor.n_ctx_for(provider["provider_id"]))
        except Exception:
            pass
        observability.write_request_log(
            request_id=request_id, key_id=key_id, protocol=protocol,
            requested_model=requested_model, resolved_model=resolved,
            provider_id=provider["provider_id"], credential_id=cred["credential_id"],
            status="success", status_code=200, latency_ms=latency_ms,
            prompt_tokens=nresp.usage.prompt_tokens, completion_tokens=nresp.usage.completion_tokens,
            cost=cost, error=None, rule_trail=trail,
            request_body=body, response_body=out_body,
            body_limit=settings.log_body_limit,
        )
        observability.write_usage_row(
            request_id=request_id, key_id=key_id, model=resolved, conversation_id=conv_id,
            prompt_tokens=nresp.usage.prompt_tokens, completion_tokens=nresp.usage.completion_tokens,
            latency_ms=latency_ms, status="success", cost=cost, error=None,
        )
        if conv_id and nresp.content:
            record_message(conv_id, "assistant", nresp.content, nresp.usage.completion_tokens, cost, resolved, key_id)
        headers = {"X-Request-Id": request_id,
                   **_cost_headers(resolved, nresp.usage, cost, key_rec),
                   **(ctx_headers or {})}
        if conv_id:
            headers["X-Conversation-Id"] = conv_id
        return JSONResponse(out_body, headers=headers)

    # every attempt failed: release the reservation without charging
    release_budget(key_id, reserve_amount)
    _observe(protocol, requested_model, None, "error",
             (time.monotonic() - started), None, 0.0)
    upstream_status = last_error.status_code if last_error else None
    status = _to_client_status(upstream_status)
    message = last_error.message if last_error else "no upstream available"
    latency_ms = (time.monotonic() - started) * 1000
    observability.write_request_log(
        request_id=request_id, key_id=key_id, protocol=protocol,
        requested_model=requested_model, resolved_model=nreq.model,
        provider_id=None, credential_id=None,
        status="error", status_code=status, latency_ms=latency_ms,
        prompt_tokens=0, completion_tokens=0, cost=0.0,
        error=message, rule_trail=trail,
        request_body=body, response_body=None,
        body_limit=settings.log_body_limit,
    )
    observability.write_usage_row(
        request_id=request_id, key_id=key_id, model=requested_model, conversation_id=conv_id,
        prompt_tokens=0, completion_tokens=0, latency_ms=latency_ms, status="error",
        cost=0.0, error=message,
    )
    extra_headers = {"Retry-After": "30"} if status == 429 else None
    return _error(protocol, status, f"all upstream attempts failed: {message}",
                  headers=extra_headers)


async def _stream_pipeline(
    client, request, body, nreq, chain, trail, protocol, key_rec,
    request_id, requested_model, conv_id, started, reserve_amount=0.0,
    ctx_headers: dict[str, str] | None = None,
):
    settings = get_settings()
    key_id = key_rec["key_id"]
    renderer: OpenAIStreamRenderer | AnthropicStreamRenderer | None = None
    last_error: UpstreamError | None = None
    orig_msgs = list(nreq.messages)
    resolved = requested_model
    provider_id = None
    credential_id = None
    attempts_so_far = 0

    async for mrow, provider, cred in _attempt_loop(client, nreq, chain, trail, key_rec):
        nreq.messages = list(orig_msgs)
        nreq.model = mrow["upstream_model"]
        _inject_prompts(nreq, mrow["model_id"], key_id)
        agen = None
        upstream_started = time.monotonic()
        try:
            agen = stream_upstream(
                client,
                api_base=provider["api_base"],
                protocol=provider["protocol"],
                api_key=cred["api_key"],
                nreq=nreq,
                default_max_tokens=mrow.get("max_tokens") or settings.default_max_tokens,
            )
            first = await agen.__anext__()
        except StopAsyncIteration:
            first = None
        except UpstreamError as exc:
            last_error = exc
            metrics.record_upstream(provider["provider_id"], provider["protocol"],
                                    time.monotonic() - upstream_started, exc.status_code)
            breaker.record_failure(provider["provider_id"], exc.status_code)
            providers.report_credential_result(cred["credential_id"], success=False, status_code=exc.status_code)
            trail.append(f"fail:{mrow['model_id']}@{provider['provider_id']} "
                         f"cred:{cred.get('label')} HTTP {exc.status_code}")
            if not _retryable(exc.status_code):
                trail.append("non-retryable upstream error: stopping fallback")
                break
            metrics.FALLBACK_HOPS.inc({"protocol": protocol})
            await _backoff(attempts_so_far)
            attempts_so_far += 1
            continue

        if first is None:
            # 200 but no usable event: treat as an upstream failure and fall back.
            if agen is not None:
                try:
                    await agen.aclose()
                except Exception:
                    pass
            last_error = UpstreamError(502, "upstream returned an empty stream")
            breaker.record_failure(provider["provider_id"], 502)
            providers.report_credential_result(cred["credential_id"], success=False, status_code=502)
            trail.append(f"fail:{mrow['model_id']}@{provider['provider_id']} empty stream")
            metrics.FALLBACK_HOPS.inc({"protocol": protocol})
            await _backoff(attempts_so_far)
            attempts_so_far += 1
            continue

        # success — from here the stream is committed to this upstream
        resolved = mrow["model_id"]
        provider_id = provider["provider_id"]
        credential_id = cred["credential_id"]
        breaker.record_success(provider["provider_id"])
        providers.report_credential_result(credential_id, success=True)
        try:
            from .categories import effective_category

            metrics.CATEGORY_REQUESTS.inc({"category": effective_category(mrow, provider)})
        except Exception:
            pass
        if protocol == "openai":
            renderer = OpenAIStreamRenderer(requested_model)
        else:
            renderer = AnthropicStreamRenderer(requested_model)
        # Seed the prompt tokens so Anthropic clients see a real input count in
        # message_start (OpenAI upstreams only report usage at the very end).
        renderer.prompt_tokens = _estimate_prompt_tokens(nreq)

        async def generate():
            nonlocal resolved
            finish_reason = None
            failure: str | None = None
            try:
                # Forward incrementally: never buffer the whole upstream stream.
                for line in renderer.add(first):
                    yield line
                if first[0] == "finish":
                    finish_reason = first[1]
                async for ev in agen:
                    for line in renderer.add(ev):
                        yield line
                    if ev[0] == "finish":
                        finish_reason = ev[1]
                for line in renderer.finish(finish_reason or "stop"):
                    yield line
            except asyncio.CancelledError:
                # Client went away mid-stream: record it as a failed request,
                # then let the cancellation propagate.
                failure = "client disconnected"
                raise
            except Exception as exc:  # mid-stream failure: emit a protocol error
                failure = f"{type(exc).__name__}: {exc}"
                if protocol == "openai":
                    payload = json.dumps({"error": {"message": failure, "type": "api_error"}}, ensure_ascii=False)
                    yield f"data: {payload}\n\n"
                    yield "data: [DONE]\n\n"
                else:
                    payload = json.dumps(anthropic_error_body(failure, 502), ensure_ascii=False)
                    yield f"event: error\ndata: {payload}\n\n"
                    yield 'event: message_stop\ndata: {"type": "message_stop"}\n\n'
            finally:
                # Shielding keeps accounting consistent when the client
                # disconnects (cancellation) mid-stream.
                with anyio.CancelScope(shield=True):
                    try:
                        await agen.aclose()
                    except Exception:
                        pass
                    latency_ms = (time.monotonic() - started) * 1000
                    p = renderer.prompt_tokens if hasattr(renderer, "prompt_tokens") else 0
                    c = renderer.completion_tokens if hasattr(renderer, "completion_tokens") else 0
                    if protocol == "openai" and renderer is not None:
                        u = renderer.usage or (p, c)
                        p, c = u
                    if p == 0:
                        p = _estimate_prompt_tokens(nreq)
                    if c == 0 and renderer is not None:
                        c = estimate_tokens(renderer.collected_text)
                    mrow2 = providers.get_model(resolved)
                    stream_usage = NUsage(
                        prompt_tokens=p, completion_tokens=c,
                        cache_read_input_tokens=getattr(renderer, "cache_read_input_tokens", 0),
                        cache_creation_input_tokens=getattr(renderer, "cache_creation_input_tokens", 0),
                    )
                    cost = providers.compute_cost(mrow2, stream_usage) if mrow2 else 0.0
                    status = "error" if failure else "success"
                    record_tokens(key_id, p + c, key_rec.get("rate_limit_tpm"))
                    providers.credit_credential_usage(credential_id, p + c, cost)
                    observability.charge_key(key_id, cost, reserved=reserve_amount)
                    sample = {"stream": True, "model": resolved,
                              "finish_reason": finish_reason, "error": failure}
                    observability.write_request_log(
                        request_id=request_id, key_id=key_id, protocol=protocol,
                        requested_model=requested_model, resolved_model=resolved,
                        provider_id=provider_id, credential_id=credential_id,
                        status=status, status_code=200 if not failure else 502,
                        latency_ms=latency_ms,
                        prompt_tokens=p, completion_tokens=c, cost=cost, error=failure,
                        rule_trail=trail, request_body=body,
                        response_body=sample, body_limit=settings.log_body_limit,
                    )
                    observability.write_usage_row(
                        request_id=request_id, key_id=key_id, model=resolved, conversation_id=conv_id,
                        prompt_tokens=p, completion_tokens=c, latency_ms=latency_ms,
                        status=status, cost=cost, error=failure,
                    )
                    if conv_id and renderer is not None and renderer.collected_text:
                        record_message(conv_id, "assistant", renderer.collected_text, c, cost, resolved, key_id)
                    usage_obj = NUsage(
                        prompt_tokens=p, completion_tokens=c,
                        cache_read_input_tokens=getattr(renderer, "cache_read_input_tokens", 0),
                        cache_creation_input_tokens=getattr(renderer, "cache_creation_input_tokens", 0),
                    )
                    _observe(protocol, resolved, provider_id,
                             "error" if failure else "success",
                             latency_ms / 1000, usage_obj, cost)
                    try:
                        from .categories import effective_category

                        mrow3 = providers.get_model(resolved)
                        prov3 = providers.get_provider(provider_id) if provider_id else None
                        if mrow3 and prov3 and effective_category(mrow3, prov3) == "local":
                            strata_monitor.record_sample(
                                resolved, prompt_tokens=p, completion_tokens=c,
                                timings=None, latency_ms=latency_ms,
                                n_ctx=strata_monitor.n_ctx_for(provider_id))
                    except Exception:
                        pass
                    if failure:
                        metrics.STREAM_ABORTS.inc({"reason": failure[:40]})

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Request-Id": request_id,
                **({"X-Conversation-Id": conv_id} if conv_id else {}),
                **(ctx_headers or {}),
            },
        )

    # all attempts failed before stream start
    status = last_error.status_code if last_error else 502
    message = last_error.message if last_error else "no upstream available"
    latency_ms = (time.monotonic() - started) * 1000
    observability.write_request_log(
        request_id=request_id, key_id=key_id, protocol=protocol,
        requested_model=requested_model, resolved_model=nreq.model,
        provider_id=None, credential_id=None,
        status="error", status_code=status, latency_ms=latency_ms,
        prompt_tokens=0, completion_tokens=0, cost=0.0,
        error=message, rule_trail=trail,
        request_body=body, response_body=None,
        body_limit=settings.log_body_limit,
    )
    return _error(protocol, status if status != 400 else 502, f"all upstream attempts failed: {message}")


def _safe_json(obj):
    try:
        return json.loads(json.dumps(obj, ensure_ascii=False, default=str))
    except Exception:
        return {"_unserializable": True}


# ---------------------------------------------------------------------------
# endpoint wiring
# ---------------------------------------------------------------------------

@router.post("/chat/completions")
@router.post("/v1/chat/completions")
async def chat_completions(request: Request):
    try:
        body = await request.json()
    except ValueError:
        return _error("openai", 400, "request body must be JSON")
    return await handle_chat(request, body, protocol="openai")


@router.post("/messages")
@router.post("/v1/messages")
async def anthropic_messages(request: Request):
    try:
        body = await request.json()
    except ValueError:
        return _error("anthropic", 400, "request body must be JSON")
    return await handle_chat(request, body, protocol="anthropic")


# ---------------------------------------------------------------------------
# /v1/messages/count_tokens - Anthropic-compatible token counting.
# Forwards to anthropic-protocol upstreams that support it; otherwise
# estimates locally with the CJK-aware estimator.
# ---------------------------------------------------------------------------

def _count_estimate(nreq, model: str | None = None) -> int:
    try:
        n, _estimated = tokenizer.count_request(nreq, model=model)
        if n > 0:
            return n
    except Exception:
        pass
    parts = []
    for m in nreq.messages:
        if m.content:
            parts.append(m.content)
        for tc in m.tool_calls:
            parts.append(tc.name + " " + tc.arguments)
    if nreq.tools:
        for t in nreq.tools:
            parts.append(t.name + " " + (t.description or ""))
    return estimate_tokens("\n".join(parts))


@router.post("/messages/count_tokens")
@router.post("/v1/messages/count_tokens")
async def count_tokens(request: Request):
    try:
        body = await request.json()
    except ValueError:
        return _error("anthropic", 400, "request body must be JSON")
    try:
        key_rec = authenticate(request)
    except HTTPException as exc:
        return _http_error("anthropic", exc)
    key_id = key_rec["key_id"]
    requested_model = body.get("model") or ""
    if not requested_model:
        return _error("anthropic", 400, "'model' is required")
    try:
        check_model_allowed(key_rec, requested_model)
        check_budget(key_rec)
        check_rate_limit(key_id, key_rec.get("rate_limit_rpm"), None)
    except HTTPException as exc:
        return _http_error("anthropic", exc)

    nreq = parse_anthropic_request(body)
    started = time.monotonic()
    request_id = str(uuid.uuid4())
    resolved = requested_model
    provider_id = credential_id = None

    mrow = providers.get_model(requested_model)
    provider = providers.get_provider(mrow["provider_id"]) if mrow else None
    cred = providers.pick_credential(provider["provider_id"]) if provider and provider.get("enabled") else None

    if provider and cred and provider["protocol"] == "anthropic":
        # forward to the upstream's real counter
        payload = render_anthropic_request(nreq, default_max_tokens=1)
        for k in ("max_tokens", "temperature", "top_p", "stop_sequences", "metadata", "stream"):
            payload.pop(k, None)
        payload["model"] = mrow["upstream_model"]
        client = get_client()
        try:
            resp = await client.post(
                provider["api_base"].rstrip("/") + "/v1/messages/count_tokens",
                headers=build_headers("anthropic", cred["api_key"]),
                json=payload,
            )
            latency_ms = (time.monotonic() - started) * 1000
            if resp.status_code == 200:
                n = int(resp.json().get("input_tokens") or 0)
                resolved = mrow["model_id"]
                provider_id = provider["provider_id"]
                credential_id = cred["credential_id"]
                providers.report_credential_result(credential_id, success=True)
                providers.credit_credential_usage(credential_id, 0, 0.0)
                observability.write_request_log(
                    request_id=request_id, key_id=key_id, protocol="count_tokens",
                    requested_model=requested_model, resolved_model=resolved,
                    provider_id=provider_id, credential_id=credential_id,
                    status="success", status_code=200, latency_ms=latency_ms,
                    prompt_tokens=n, completion_tokens=0, cost=0.0,
                    error=None, rule_trail=["count_tokens: upstream"],
                    request_body=body, response_body={"input_tokens": n},
                    body_limit=get_settings().log_body_limit)
                return JSONResponse({"input_tokens": n})
            providers.report_credential_result(credential_id, success=False, status_code=resp.status_code)
        except Exception:
            providers.report_credential_result(credential_id, success=False, status_code=None)

    # local estimate fallback
    n = _count_estimate(nreq, model=requested_model)
    record_tokens(key_id, n, key_rec.get("rate_limit_tpm"))
    observability.write_request_log(
        request_id=request_id, key_id=key_id, protocol="count_tokens",
        requested_model=requested_model, resolved_model=resolved,
        provider_id=provider_id, credential_id=credential_id,
        status="success", status_code=200, latency_ms=(time.monotonic() - started) * 1000,
        prompt_tokens=n, completion_tokens=0, cost=0.0,
        error=None, rule_trail=["count_tokens: local estimate"],
        request_body=body, response_body={"input_tokens": n},
        body_limit=get_settings().log_body_limit)
    return JSONResponse({"input_tokens": n})


# ---------------------------------------------------------------------------
# /v1/embeddings - OpenAI-compatible embeddings bridge.
# Requires a model mapped to an openai-protocol provider exposing /embeddings.
# ---------------------------------------------------------------------------

@router.post("/embeddings")
@router.post("/v1/embeddings")
async def embeddings(request: Request):
    try:
        body = await request.json()
    except ValueError:
        return _error("openai", 400, "request body must be JSON")
    try:
        key_rec = authenticate(request)
    except HTTPException as exc:
        return _http_error("openai", exc)
    key_id = key_rec["key_id"]
    requested_model = body.get("model") or ""
    if not requested_model:
        return _error("openai", 400, "'model' is required")
    raw_input = body.get("input")
    if raw_input is None or raw_input == "":
        return _error("openai", 400, "'input' is required")
    inputs = raw_input if isinstance(raw_input, list) else [raw_input]
    inputs = [x if isinstance(x, str) else json.dumps(x, ensure_ascii=False) for x in inputs]
    try:
        check_model_allowed(key_rec, requested_model)
        check_budget(key_rec)
        check_rate_limit(key_id, key_rec.get("rate_limit_rpm"), None)
        check_tpm(key_id, key_rec.get("rate_limit_tpm"))
    except HTTPException as exc:
        return _http_error("openai", exc)

    mrow = providers.get_model(requested_model)
    if mrow is None:
        return _error("openai", 404, f"model '{requested_model}' is not registered")
    provider = providers.get_provider(mrow["provider_id"])
    if provider is None or not provider.get("enabled"):
        return _error("openai", 502, "provider is disabled")
    if provider["protocol"] != "openai":
        return _error("openai", 400, "embeddings requires a model on an openai-protocol provider")

    settings = get_settings()
    request_id = str(uuid.uuid4())
    started = time.monotonic()
    client = get_client()
    payload = {"model": mrow["upstream_model"], "input": inputs}
    if body.get("encoding_format"):
        payload["encoding_format"] = body["encoding_format"]
    if body.get("dimensions"):
        payload["dimensions"] = body["dimensions"]

    cache = _get_embed_cache()
    cache_key = hashlib.sha256(
        json.dumps([requested_model, inputs, body.get("dimensions"),
                    body.get("encoding_format")], sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    cached = cache.get(cache_key)
    if cached is not None:
        cache.hit()
        latency_ms = (time.monotonic() - started) * 1000
        observability.write_request_log(
            request_id=request_id, key_id=key_id, protocol="embeddings",
            requested_model=requested_model, resolved_model=mrow["model_id"],
            provider_id=provider["provider_id"], credential_id=None,
            status="success", status_code=200, latency_ms=latency_ms,
            prompt_tokens=0, completion_tokens=0, cost=0.0,
            error=None, rule_trail=["cache hit"],
            request_body={"model": requested_model, "inputs": len(inputs)},
            response_body={"cache": "hit", "vectors": len(cached.get("data", []))},
            body_limit=settings.log_body_limit)
        return JSONResponse(dict(cached), headers={"X-Cache": "HIT"})

    last_error = None
    for _ in range(2):  # up to two credential picks
        cred = providers.pick_credential(provider["provider_id"])
        if cred is None:
            break
        try:
            resp = await client.post(
                provider["api_base"].rstrip("/") + "/embeddings",
                headers=build_headers("openai", cred["api_key"]),
                json=payload,
            )
        except httpx.HTTPError as exc:
            last_error = UpstreamError(502, f"upstream connection failed: {type(exc).__name__}")
            providers.report_credential_result(cred["credential_id"], success=False, status_code=None)
            continue
        if resp.status_code != 200:
            last_error = UpstreamError(resp.status_code, f"upstream HTTP {resp.status_code}: {resp.text[:300]}")
            providers.report_credential_result(cred["credential_id"], success=False, status_code=resp.status_code)
            continue

        obj = resp.json()
        latency_ms = (time.monotonic() - started) * 1000
        providers.report_credential_result(cred["credential_id"], success=True)
        usage = obj.get("usage") or {}
        p = usage.get("prompt_tokens") or 0
        if p == 0:
            p = estimate_tokens("\n".join(inputs))
        obj["model"] = requested_model
        obj.setdefault("object", "list")
        obj.setdefault("data", [])
        for i, item in enumerate(obj["data"]):
            item.setdefault("object", "embedding")
            item.setdefault("index", i)
        obj["usage"] = {"prompt_tokens": p, "total_tokens": usage.get("total_tokens") or p}
        cost = providers.compute_cost(mrow, p, 0)
        record_tokens(key_id, p, key_rec.get("rate_limit_tpm"))
        providers.credit_credential_usage(cred["credential_id"], p, cost)
        observability.charge_key(key_id, cost)
        observability.write_request_log(
            request_id=request_id, key_id=key_id, protocol="embeddings",
            requested_model=requested_model, resolved_model=mrow["model_id"],
            provider_id=provider["provider_id"], credential_id=cred["credential_id"],
            status="success", status_code=200, latency_ms=latency_ms,
            prompt_tokens=p, completion_tokens=0, cost=cost,
            error=None, rule_trail=[], request_body={"model": requested_model, "inputs": len(inputs)},
            response_body={"prompt_tokens": p, "vectors": len(obj["data"])},
            body_limit=settings.log_body_limit)
        observability.write_usage_row(
            request_id=request_id, key_id=key_id, model=mrow["model_id"], conversation_id=None,
            prompt_tokens=p, completion_tokens=0, latency_ms=latency_ms,
            status="success", cost=cost, error=None)
        cache.set(cache_key, obj)
        return JSONResponse(obj)

    upstream_status = last_error.status_code if last_error else None
    status = _to_client_status(upstream_status)
    message = last_error.message if last_error else "no available credential"
    observability.write_request_log(
        request_id=request_id, key_id=key_id, protocol="embeddings",
        requested_model=requested_model, resolved_model=requested_model,
        provider_id=provider["provider_id"], credential_id=None,
        status="error", status_code=status, latency_ms=(time.monotonic() - started) * 1000,
        prompt_tokens=0, completion_tokens=0, cost=0.0,
        error=message, rule_trail=[], request_body={"model": requested_model, "inputs": len(inputs)},
        response_body=None, body_limit=settings.log_body_limit)
    return _error("openai", status, message)


# ---------------------------------------------------------------------------
# /v1/judge & /v1/guard - Laya System-1 decision engine (local, token-free).
# Auth: gateway client key OR admin Basic (console playground). Usage is logged.
# ---------------------------------------------------------------------------

def _operator_key_id(request: Request) -> str:
    """Accept a gateway client key (Bearer/x-api-key) OR admin Basic auth.
    Returns the key_id to attribute usage to; raises 401 on failure."""
    auth_hdr = request.headers.get("authorization", "")
    if auth_hdr.lower().startswith("basic "):
        try:
            import base64 as _b64
            import secrets as _secrets
            from .config import get_settings as _gs
            raw = _b64.b64decode(auth_hdr[6:]).decode()
            user, pwd = raw.split(":", 1)
            s = _gs()
            if (_secrets.compare_digest(user.encode(), s.admin_user.encode())
                    and _secrets.compare_digest(pwd.encode(), s.admin_password.encode())):
                return "admin-console"
        except Exception:
            pass
    rec = authenticate(request)
    return rec["key_id"]


async def _laya_proxy(request: Request, body: dict, path: str, protocol_tag: str):
    try:
        key_id = _operator_key_id(request)
    except HTTPException as exc:
        return _http_error(protocol_tag, exc)

    check_rate_limit(key_id, 600, None)
    state = body.get("state")
    if state is None:
        return _error(protocol_tag, 400, "'state' is required")

    settings = get_settings()
    request_id = str(uuid.uuid4())
    started = time.monotonic()
    try:
        from .laya_client import laya_request
        result = await laya_request(path, body)
    except Exception as exc:
        err = getattr(exc, "message", str(exc))
        status = getattr(exc, "status_code", 502)
        latency_ms = (time.monotonic() - started) * 1000
        observability.write_request_log(
            request_id=request_id, key_id=key_id, protocol=protocol_tag,
            requested_model="laya-multilingual", resolved_model="laya-multilingual",
            provider_id="laya", credential_id=None,
            status="error", status_code=int(status) if isinstance(status, int) else 502,
            latency_ms=latency_ms, prompt_tokens=0, completion_tokens=0, cost=0.0,
            error=err, rule_trail=[],
            request_body={"state_bytes": len(str(body.get("state") or ""))},
            response_body=None, body_limit=settings.log_body_limit)
        code = int(status) if isinstance(status, int) and status < 500 else 502
        return _error(protocol_tag, code, f"决策引擎错误: {err}")

    latency_ms = (time.monotonic() - started) * 1000
    observability.write_request_log(
        request_id=request_id, key_id=key_id, protocol=protocol_tag,
        requested_model="laya-multilingual", resolved_model="laya-multilingual",
        provider_id="laya", credential_id=None,
        status="success", status_code=200, latency_ms=latency_ms,
        prompt_tokens=0, completion_tokens=0, cost=0.0,
        error=None, rule_trail=[], request_body={"state_bytes": len(str(body.get("state") or ""))},
        response_body={"answers": list((result.get("answers") or {}).keys())},
        body_limit=settings.log_body_limit)
    result["request_id"] = request_id
    return JSONResponse(result)


@router.post("/v1/judge")
async def laya_judge(request: Request):
    try:
        body = await request.json()
    except ValueError:
        return _error("laya", 400, "request body must be JSON")
    return await _laya_proxy(request, body, "/v1/judge", "laya-judge")


@router.post("/v1/guard")
async def laya_guard(request: Request):
    try:
        body = await request.json()
    except ValueError:
        return _error("laya", 400, "request body must be JSON")
    body.pop("questions", None)  # server-side guardrails preset
    return await _laya_proxy(request, body, "/v1/guard", "laya-guard")


# ---------------------------------------------------------------------------
# GET /v1/usage - self-service usage query for the caller's own API key.
# Same auth as model calls (client key); admins may pass X-Admin-Key? no -
# admins use /admin/keys/{id}/usage. Returns quota, limits and breakdowns.
# ---------------------------------------------------------------------------

@router.get("/usage")
@router.get("/v1/usage")
async def v1_usage(request: Request, days: int = 7):
    try:
        rec = authenticate(request)
    except HTTPException as exc:
        return _http_error("openai", exc)
    key_id = rec["key_id"]
    db = get_db()
    key = db.one(
        "SELECT key_id, name, rate_limit_rpm, rate_limit_tpm, max_budget, total_spend, "
        "expires_at, enabled FROM api_keys WHERE key_id = ?", (key_id,))
    window = f"-{max(1, min(days, 90))} day"
    totals = db.one(
        "SELECT COUNT(*) AS requests, COALESCE(SUM(total_tokens),0) AS tokens, "
        "COALESCE(SUM(cost),0) AS cost, "
        "COALESCE(SUM(CASE WHEN status != 'success' THEN 1 ELSE 0 END),0) AS errors "
        "FROM request_logs WHERE key_id = ? AND ts >= datetime('now', ?)", (key_id, window))
    per_day = db.query(
        "SELECT date(ts) AS day, COUNT(*) AS requests, COALESCE(SUM(total_tokens),0) AS tokens, "
        "COALESCE(SUM(cost),0) AS cost FROM request_logs "
        "WHERE key_id = ? AND ts >= datetime('now', ?) GROUP BY date(ts) ORDER BY day", (key_id, window))
    per_model = db.query(
        "SELECT resolved_model AS model, COUNT(*) AS requests, COALESCE(SUM(total_tokens),0) AS tokens, "
        "COALESCE(SUM(cost),0) AS cost FROM request_logs "
        "WHERE key_id = ? AND ts >= datetime('now', ?) GROUP BY resolved_model ORDER BY cost DESC", (key_id, window))
    budget = key["max_budget"]
    return {
        "key": {"key_id": key["key_id"], "name": key["name"], "enabled": key["enabled"],
                "rate_limit_rpm": key["rate_limit_rpm"], "rate_limit_tpm": key["rate_limit_tpm"],
                "expires_at": key["expires_at"]},
        "window_days": days,
        "totals": totals,
        "budget": {"max_budget": budget, "total_spend": key["total_spend"],
                   "remaining": (budget - (key["total_spend"] or 0)) if budget is not None else None},
        "per_day": per_day,
        "per_model": per_model,
    }
