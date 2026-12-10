"""Thin wrapper over the Anthropic SDK: structured calls and tool-use turns, timed and costed.

Prices come from config/model_pricing.yaml (checked against Anthropic's pricing page).
Not run directly; the agents and the eval import it.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Generic, TypeVar

import anthropic
from dotenv import load_dotenv
from pydantic import BaseModel

from opsmesh.config import ROOT, ModelPrice, load_pricing

load_dotenv(ROOT / ".env")

DEFAULT_MODEL = "claude-sonnet-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Haiku has no server-side fallback: with fallbacks="default" a decline stays declined, and a
# list of fallback models is a 400. So the parameter is only sent to other models.
NO_FALLBACK_PREFIXES = ("claude-haiku-",)

T = TypeVar("T", bound=BaseModel)


def model_name() -> str:
    return os.getenv("OPSMESH_MODEL", DEFAULT_MODEL)


def api_key_available() -> bool:
    return bool(os.getenv("ANTHROPIC_API_KEY"))


def supports_fallback(model: str) -> bool:
    return not model.startswith(NO_FALLBACK_PREFIXES)


def price_for(model: str) -> ModelPrice | None:
    return load_pricing().models.get(model)


class LLMRefusal(RuntimeError):
    """The model declined; the invoice goes to a person instead."""


@dataclass
class LLMResult(Generic[T]):
    output: T
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cost_usd: float
    duration_ms: int
    thinking_summary: str
    request_id: str | None
    cache_write_tokens: int = 0


@dataclass
class TokenUsage:
    """Token counts for one call or a sum of calls. input_tokens excludes cached tokens, as the API reports it."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @classmethod
    def of(cls, usage) -> "TokenUsage":
        return cls(input_tokens=usage.input_tokens or 0, output_tokens=usage.output_tokens or 0,
                   cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
                   cache_write_tokens=getattr(usage, "cache_creation_input_tokens", 0) or 0)

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(self.input_tokens + other.input_tokens, self.output_tokens + other.output_tokens,
                          self.cache_read_tokens + other.cache_read_tokens,
                          self.cache_write_tokens + other.cache_write_tokens)


def cost_usd(model: str, tokens: TokenUsage) -> float:
    """What the tokens cost on `model`, from config/model_pricing.yaml. 0.0 for a model not in the table."""
    p = price_for(model)
    if p is None:
        return 0.0
    total = (tokens.input_tokens * p.input + tokens.output_tokens * p.output
             + tokens.cache_read_tokens * p.cache_read + tokens.cache_write_tokens * p.cache_write)
    return round(float(total / 1_000_000), 8)


def _fallback_kwargs(model: str) -> dict:
    return {"betas": [FALLBACK_BETA], "fallbacks": "default"} if supports_fallback(model) else {}


_client: anthropic.Anthropic | None = None


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(max_retries=3, timeout=180.0)
    return _client


def access_problem(model: str) -> str | None:
    """Free check (a model lookup, no tokens) that the API key works and the model ID exists.

    Returns a plain-English problem, or None if Claude is reachable with this key and model.
    """
    try:
        client().with_options(max_retries=1, timeout=30.0).models.retrieve(model)
    except anthropic.AuthenticationError:
        return ("The Claude API rejected ANTHROPIC_API_KEY (401 invalid x-api-key). "
                "Create a new key in the Claude Console and put it in .env.")
    except anthropic.PermissionDeniedError:
        return f"This API key isn't allowed to use {model} (403)."
    except anthropic.NotFoundError:
        return f"The Claude API has no model called {model}. Check the model ID."
    except anthropic.APIConnectionError:
        return "Couldn't reach the Claude API. Check the internet connection."
    except anthropic.APIStatusError as e:
        return f"The Claude API answered {e.status_code} to a model lookup for {model}."
    return None


def structured_call(*, system: str, content: list[dict], output_format: type[T], effort: str = "medium",
                    max_tokens: int = 16000) -> LLMResult[T]:
    """One Messages API call whose reply is parsed and validated into `output_format`.

    - Adaptive thinking with summarised display, so the step log can show *why*.
    - Server-side fallback ("default") so a rare classifier decline is retried
      on another model rather than failing the invoice (not on Haiku, which has none).
    - The system prompt is marked cacheable; it's identical across the batch.
    """
    model = model_name()
    started = time.perf_counter()
    resp = client().beta.messages.parse(
        model=model,
        max_tokens=max_tokens,
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": content}],
        thinking={"type": "adaptive", "display": "summarized"},
        output_config={"effort": effort},
        output_format=output_format,
        **_fallback_kwargs(model),
    )
    duration_ms = int((time.perf_counter() - started) * 1000)

    if resp.stop_reason == "refusal":
        category = getattr(resp.stop_details, "category", None) if resp.stop_details else None
        raise LLMRefusal(f"Model declined (category: {category or 'unspecified'})")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("Model hit max_tokens before finishing the structured output")
    parsed = resp.parsed_output
    if parsed is None:
        raise RuntimeError("Model returned no parseable structured output")

    thinking = "\n".join(b.thinking for b in resp.content if b.type == "thinking" and b.thinking).strip()
    served_by = resp.model or model
    tokens = TokenUsage.of(resp.usage)
    return LLMResult(
        output=parsed,
        model=served_by,
        input_tokens=tokens.input_tokens,
        output_tokens=tokens.output_tokens,
        cache_read_tokens=tokens.cache_read_tokens,
        cost_usd=cost_usd(served_by if price_for(served_by) else model, tokens),
        duration_ms=duration_ms,
        thinking_summary=thinking,
        request_id=getattr(resp, "_request_id", None),
        cache_write_tokens=tokens.cache_write_tokens,
    )


def tool_turn(*, system: str, tools: list[dict], messages: list[dict], effort: str = "low",
              max_tokens: int = 8000):
    """One Messages API turn in a tool-use loop. Returns the SDK response unchanged.

    Caching: an explicit breakpoint on the system prompt caches the tool definitions and the
    system prompt, which are byte-identical for every invoice in a batch. The top-level
    cache_control caches the growing conversation within one invoice's loop, so each turn
    re-reads the previous turns from cache. Neither edits an earlier message, which keeps
    the conversation append-only as preserved thinking requires.
    """
    model = model_name()
    return client().beta.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        tools=tools,
        messages=messages,
        thinking={"type": "adaptive", "display": "summarized"},
        output_config={"effort": effort},
        cache_control={"type": "ephemeral"},
        **_fallback_kwargs(model),
    )
