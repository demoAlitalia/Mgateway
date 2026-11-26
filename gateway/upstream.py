"""Upstream HTTP driver (httpx, both protocols, streaming aware).

A single process-wide ``AsyncClient`` is reused for every request so that
connections (and TLS sessions) are pooled.  Tests that do not run the app
lifespan fall back to a lazily created client.
"""
from __future__ import annotations

import asyncio
import weakref
from typing import AsyncIterator

import httpx

from .config import get_settings
from .protocols.convert import render_anthropic_request, render_openai_request
from .protocols.normalize import NRequest, NResponse
from .protocols.streaming import AnthropicUpstreamStreamParser, OpenAIUpstreamStreamParser
from .protocols.convert import parse_anthropic_response, parse_openai_response

# Safety valve for a misbehaving upstream that never terminates an event.
MAX_SSE_BUFFER = 1 * 1024 * 1024


class UpstreamError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


# One client per event loop: an AsyncClient is bound to the loop that created
# it, and the test client / uvicorn may run several loops over a process life.
_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = (
    weakref.WeakKeyDictionary()
)


def build_client() -> httpx.AsyncClient:
    s = get_settings()
    return httpx.AsyncClient(
        timeout=httpx.Timeout(
            connect=s.upstream_connect_timeout,
            read=s.upstream_read_timeout,
            write=60.0,
            pool=60.0,
        ),
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
        # Keep redirects off: a provider must not be able to bounce the
        # request (and its credential) to an unexpected host.
        follow_redirects=False,
    )


def init_client() -> httpx.AsyncClient:
    """Create (or return) the shared client for the current event loop."""
    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if client is None or client.is_closed:
        client = build_client()
        _clients[loop] = client
    return client


def get_client() -> httpx.AsyncClient:
    return init_client()


async def close_client() -> None:
    loop = asyncio.get_running_loop()
    client = _clients.pop(loop, None)
    if client is not None and not client.is_closed:
        await client.aclose()


def build_headers(protocol: str, api_key: str) -> dict:
    from .logging_setup import request_id_var

    rid = request_id_var.get()
    trace = {"X-Request-Id": rid} if rid else {}
    if protocol == "anthropic":
        return {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            **trace,
        }
    return {"Authorization": f"Bearer {api_key}", "content-type": "application/json", **trace}


def build_payload(nreq: NRequest, protocol: str, default_max_tokens: int) -> dict:
    if protocol == "anthropic":
        return render_anthropic_request(nreq, default_max_tokens=default_max_tokens)
    return render_openai_request(nreq, for_upstream=True)


def upstream_url(api_base: str, protocol: str) -> str:
    base = api_base.rstrip("/")
    if protocol == "anthropic":
        return f"{base}/v1/messages"
    return f"{base}/chat/completions"


async def call_upstream(
    client: httpx.AsyncClient,
    *,
    api_base: str,
    protocol: str,
    api_key: str,
    nreq: NRequest,
    default_max_tokens: int,
) -> NResponse:
    """Non-streaming upstream call -> normalized response (raises UpstreamError)."""
    url = upstream_url(api_base, protocol)
    payload = build_payload(nreq, protocol, default_max_tokens)
    headers = build_headers(protocol, api_key)
    try:
        resp = await client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise UpstreamError(502, f"upstream connection failed: {type(exc).__name__}: {exc}") from exc
    if resp.status_code != 200:
        raise UpstreamError(resp.status_code, f"upstream HTTP {resp.status_code}: {resp.text[:300]}")
    try:
        obj = resp.json()
    except ValueError as exc:
        raise UpstreamError(502, "upstream returned non-JSON body") from exc
    if protocol == "anthropic":
        return parse_anthropic_response(obj)
    return parse_openai_response(obj)


def _split_events(chunk: str) -> tuple[list[str], str]:
    """Split a raw SSE buffer into complete event blocks (LF-normalized)."""
    blocks = chunk.split("\n\n")
    # The last element is an incomplete block (or empty) - keep it buffered.
    return blocks[:-1], blocks[-1]


async def stream_upstream(
    client: httpx.AsyncClient,
    *,
    api_base: str,
    protocol: str,
    api_key: str,
    nreq: NRequest,
    default_max_tokens: int,
) -> AsyncIterator[tuple]:
    """Streaming upstream call -> iterator of normalized events.

    Raises UpstreamError before any event is yielded if the upstream
    rejects the request (non-200 status), returns a non-SSE body, or
    reports an error event mid-stream.
    """
    nreq.stream = True
    url = upstream_url(api_base, protocol)
    payload = build_payload(nreq, protocol, default_max_tokens)
    headers = build_headers(protocol, api_key)
    try:
        resp = await client.send(
            client.build_request("POST", url, headers=headers, json=payload), stream=True
        )
    except httpx.HTTPError as exc:
        raise UpstreamError(502, f"upstream connection failed: {type(exc).__name__}: {exc}") from exc
    if resp.status_code != 200:
        body = (await resp.aread()).decode(errors="replace")[:300]
        await resp.aclose()
        raise UpstreamError(resp.status_code, f"upstream HTTP {resp.status_code}: {body}")

    parser: OpenAIUpstreamStreamParser | AnthropicUpstreamStreamParser = (
        AnthropicUpstreamStreamParser() if protocol == "anthropic" else OpenAIUpstreamStreamParser()
    )
    buffer = ""
    try:
        async for raw in resp.aiter_text():
            # Normalize CRLF/CR so SSE frames from Windows-style servers split.
            buffer = (buffer + raw).replace("\r\n", "\n").replace("\r", "\n")
            blocks, buffer = _split_events(buffer)
            for block in blocks:
                for ev in parser.parse_raw_sse(block):
                    if ev[0] == "end":
                        return
                    if ev[0] == "error":
                        raise UpstreamError(502, f"upstream stream error: {ev[1]}")
                    yield ev
            if len(buffer) > MAX_SSE_BUFFER:
                raise UpstreamError(502, "upstream SSE frame exceeded buffer limit")
        # Flush a trailing block that arrived without a final blank line.
        for ev in parser.parse_raw_sse(buffer):
            if ev[0] == "end":
                return
            if ev[0] == "error":
                raise UpstreamError(502, f"upstream stream error: {ev[1]}")
            yield ev
    except httpx.HTTPError as exc:
        raise UpstreamError(504, f"upstream stream interrupted: {type(exc).__name__}: {exc}") from exc
    finally:
        await resp.aclose()
