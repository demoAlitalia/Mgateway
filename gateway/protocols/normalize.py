"""Internal normalized request/response model (OpenAI Chat semantics)."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class NToolCall:
    id: str
    name: str
    arguments: str = "{}"  # JSON string


@dataclass
class NImage:
    """One image attached to a user message."""

    url: str | None = None          # http(s) URL
    b64: str | None = None          # base64 payload (no data: prefix)
    media_type: str = "image/png"


@dataclass
class NMessage:
    role: str                       # system | user | assistant | tool
    content: str | None = None
    images: list[NImage] = field(default_factory=list)
    tool_calls: list[NToolCall] = field(default_factory=list)   # assistant
    tool_call_id: str | None = None                              # role == "tool"
    name: str | None = None

    @property
    def is_empty(self) -> bool:
        return not (self.content or self.images or self.tool_calls)


@dataclass
class NTool:
    name: str
    description: str | None = None
    parameters: dict = field(default_factory=dict)


@dataclass
class NUsage:
    """Token usage. ``prompt_tokens`` is the *total* input count.

    ``cache_read_input_tokens`` / ``cache_creation_input_tokens`` are subsets of
    the prompt that are billed at a different (usually cheaper) rate. Anthropic
    reports them separately from ``input_tokens``; OpenAI folds cached tokens
    into ``prompt_tokens`` and exposes the hit count under
    ``prompt_tokens_details.cached_tokens``.
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    reasoning_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass
class NRequest:
    model: str
    messages: list[NMessage] = field(default_factory=list)
    tools: list[NTool] | None = None
    # OpenAI semantics: "auto" | "none" | "required" | {"type":"function","function":{"name":X}}
    tool_choice: str | dict | None = None
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    stop: list[str] | None = None
    stream: bool = False
    user: str | None = None
    extra: dict = field(default_factory=dict)


@dataclass
class NResponse:
    content: str | None = None
    reasoning: str | None = None      # chain-of-thought text when upstream provides it
    tool_calls: list[NToolCall] = field(default_factory=list)
    finish_reason: str | None = None  # openai semantics
    usage: NUsage = field(default_factory=NUsage)
    model: str | None = None
    raw_id: str | None = None
    timings: dict | None = None    # upstream timing telemetry (llama.cpp/Strata)


def map_stop_to_openai(reason: str | None) -> str | None:
    return {
        "end_turn": "stop",
        "stop_sequence": "stop",
        "max_tokens": "length",
        "tool_use": "tool_calls",
        "refusal": "content_filter",
        "stop": "stop",
        "length": "length",
        "tool_calls": "tool_calls",
        "content_filter": "content_filter",
    }.get(reason or "", "stop")


def map_stop_to_anthropic(reason: str | None) -> str:
    return {
        "stop": "end_turn",
        "length": "max_tokens",
        "tool_calls": "tool_use",
        "content_filter": "end_turn",
        "end_turn": "end_turn",
        "max_tokens": "max_tokens",
        "tool_use": "tool_use",
    }.get(reason or "", "end_turn")
