"""Unified gateway protocol layer.

``normalize``  - internal request/response model (OpenAI Chat semantics).
``convert``    - parse/render between OpenAI & Anthropic wire formats.
``streaming``  - SSE parsing (upstream) and rendering (client-facing).

Any client protocol can be served by any provider protocol:

    client(anthropic) -> parse_anthropic -> render_openai  -> openai upstream
    client(openai)    -> parse_openai    -> render_anthropic -> anthropic upstream
"""
from .normalize import (
    NMessage, NRequest, NResponse, NTool, NToolCall, NUsage,
    map_stop_to_anthropic, map_stop_to_openai,
)
from .convert import (
    parse_openai_request,
    parse_anthropic_request,
    render_openai_request,
    render_anthropic_request,
    parse_openai_response,
    parse_anthropic_response,
    render_openai_response,
    render_anthropic_response,
    openai_error_body,
    anthropic_error_body,
    error_status_for_anthropic,
)
from .streaming import (
    OpenAIStreamRenderer,
    AnthropicStreamRenderer,
    OpenAIUpstreamStreamParser,
    AnthropicUpstreamStreamParser,
    sse_data_lines,
    estimate_tokens,
)

__all__ = [
    "NMessage", "NRequest", "NResponse", "NTool", "NToolCall", "NUsage",
    "map_stop_to_anthropic", "map_stop_to_openai",
    "parse_openai_request", "parse_anthropic_request",
    "render_openai_request", "render_anthropic_request",
    "parse_openai_response", "parse_anthropic_response",
    "render_openai_response", "render_anthropic_response",
    "openai_error_body", "anthropic_error_body", "error_status_for_anthropic",
    "OpenAIStreamRenderer", "AnthropicStreamRenderer",
    "OpenAIUpstreamStreamParser", "AnthropicUpstreamStreamParser",
    "sse_data_lines", "estimate_tokens",
]
