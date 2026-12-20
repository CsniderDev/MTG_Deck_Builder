"""Provider adapters behind ``LLMService``.

Each adapter knows how to send one prompt to its vendor in JSON mode and return
the raw text, and which of its vendor's exceptions are worth retrying. Prompting,
JSON parsing, retries, the daily call budget and the circuit breaker all live in
``LLMService`` and are shared by every provider.

Select a provider with ``LLM_PROVIDER`` (``gemini``, ``openai`` or ``anthropic``) and
give it the matching API key (``GEMINI_API_KEY`` / ``OPENAI_API_KEY`` /
``ANTHROPIC_API_KEY``).

Every adapter appends one entry per call to ``usage`` (tokens the vendor reported, web
searches), which ``scripts/compare_llms.py`` turns into a cost per build.
"""
from __future__ import annotations

import logging
from collections import deque
from contextvars import ContextVar
from typing import Any, Optional, Protocol

from ..config import Settings

logger = logging.getLogger(__name__)

SUPPORTED_PROVIDERS = ("gemini", "openai", "anthropic")
# Other names accepted for a provider in LLM_PROVIDER.
PROVIDER_ALIASES = {"claude": "anthropic", "chatgpt": "openai"}


class LLMEmptyResponseError(Exception):
    """Raised when a provider answers without any text; the message carries diagnostics."""


class LLMProvider(Protocol):
    name: str
    label: str
    model: str
    usage: "deque[dict[str, Any]]"

    async def generate_json_text(self, prompt: str) -> str:
        """Send ``prompt`` in JSON mode and return the response text (non-empty)."""
        ...

    async def generate_research_text(self, prompt: str) -> str:
        """Send ``prompt`` with web search enabled and return the response text.

        Search tools can't be combined with strict JSON mode, so the prompt asks for
        JSON and the caller parses it tolerantly.
        """
        ...

    def is_retryable(self, exc: Exception) -> bool:
        """Return True for transient failures worth retrying."""
        ...


# The usage entries of the LLM call in progress: ``LLMService._generate_json`` sets a
# fresh list around each call (each call runs in its own task context, so concurrent
# calls don't mix) and charges the real tokens - thinking included - to the daily budget.
CALL_USAGE: ContextVar[Optional[list[dict[str, Any]]]] = ContextVar("llm_call_usage", default=None)
# Entries kept per provider; a long-running server must not grow the log forever.
USAGE_LOG_SIZE = 500


def _new_usage_log() -> "deque[dict[str, Any]]":
    return deque(maxlen=USAGE_LOG_SIZE)


class _UsageLog:
    """One entry per call: what the vendor billed (as reported in its response)."""

    usage: "deque[dict[str, Any]]"

    def _record_usage(self, kind: str, input_tokens: Any, output_tokens: Any, searches: int = 0) -> None:
        entry = {
            "kind": kind,
            "input_tokens": int(input_tokens or 0),
            "output_tokens": int(output_tokens or 0),
            "searches": int(searches or 0),
        }
        self.usage.append(entry)
        sink = CALL_USAGE.get()
        if sink is not None:
            sink.append(entry)


def _message_looks_transient(exc: Exception) -> bool:
    message = str(exc).upper()
    return any(token in message for token in ("503", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "429"))


class GeminiProvider(_UsageLog):
    name = "gemini"
    label = "Gemini"

    def __init__(
        self, api_key: str, model: str, thinking_budget: int = -1, max_output_tokens: int = 8192
    ) -> None:
        from google import genai
        from google.genai import types as genai_types

        self.model = model
        self.usage = _new_usage_log()
        self._thinking_budget = thinking_budget
        # Caps each reply's length (and cost). Thinking tokens count toward it.
        self._max_output_tokens = max_output_tokens
        # Pin the API version: google-genai 3.x defaults to "v1", which rejects JSON mode
        # ("JSON mode is not enabled for api version v1"). v1beta works on 2.x and 3.x.
        self._client = genai.Client(
            api_key=api_key,
            http_options=genai_types.HttpOptions(api_version="v1beta"),
        )

    async def generate_json_text(self, prompt: str) -> str:
        from google.genai import types as genai_types

        response = await self._client.aio.models.generate_content(
            model=self.model,
            contents=prompt,
            config=genai_types.GenerateContentConfig(
                response_mime_type="application/json",
                max_output_tokens=self._max_output_tokens,
                thinking_config=(
                    genai_types.ThinkingConfig(thinking_budget=self._thinking_budget)
                    if self._thinking_budget >= 0
                    else None
                ),
            ),
        )
        self._record(response, "json")
        return self._text_of(response)

    async def generate_research_text(self, prompt: str) -> str:
        from google.genai import types as genai_types

        response = await self._client.aio.models.generate_content(
            model=self.model,
            contents=prompt,
            config=genai_types.GenerateContentConfig(
                tools=[genai_types.Tool(google_search=genai_types.GoogleSearch())],
                max_output_tokens=self._max_output_tokens,
                thinking_config=(
                    genai_types.ThinkingConfig(thinking_budget=self._thinking_budget)
                    if self._thinking_budget >= 0
                    else None
                ),
            ),
        )
        self._record(response, "research")
        return self._text_of(response)

    def _record(self, response: Any, kind: str) -> None:
        meta = getattr(response, "usage_metadata", None)
        # Thinking is billed as output. Grounding is billed per prompt that searched.
        candidates = getattr(response, "candidates", None) or []
        grounding = getattr(candidates[0], "grounding_metadata", None) if candidates else None
        searched = bool(getattr(grounding, "web_search_queries", None))
        self._record_usage(
            kind,
            # Search results the model read are billed as input too.
            (getattr(meta, "prompt_token_count", 0) or 0) + (getattr(meta, "tool_use_prompt_token_count", 0) or 0),
            (getattr(meta, "candidates_token_count", 0) or 0) + (getattr(meta, "thoughts_token_count", 0) or 0),
            1 if searched else 0,
        )

    @staticmethod
    def _text_of(response) -> str:
        text = (getattr(response, "text", "") or "").strip()
        if not text:
            candidates = getattr(response, "candidates", None) or []
            finish = getattr(candidates[0], "finish_reason", None) if candidates else None
            feedback = getattr(response, "prompt_feedback", None)
            raise LLMEmptyResponseError(f"finish_reason={finish} prompt_feedback={feedback}")
        return text

    def is_retryable(self, exc: Exception) -> bool:
        from google.genai import errors as genai_errors

        if isinstance(exc, genai_errors.ServerError) and getattr(exc, "status_code", None) in {
            429,
            500,
            503,
            504,
        }:
            return True
        return _message_looks_transient(exc)


class OpenAIProvider(_UsageLog):
    name = "openai"
    label = "ChatGPT"

    def __init__(self, api_key: str, model: str, max_output_tokens: int = 8192) -> None:
        from openai import AsyncOpenAI

        self.model = model
        self.usage = _new_usage_log()
        self._max_output_tokens = max_output_tokens
        self._client = AsyncOpenAI(api_key=api_key)

    async def generate_json_text(self, prompt: str) -> str:
        # JSON mode requires the word "JSON" somewhere in the messages; every prompt
        # LLMService sends ends with the JSON schema instructions, so that holds.
        response = await self._client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
            max_completion_tokens=self._max_output_tokens,
        )
        usage = getattr(response, "usage", None)
        self._record_usage("json", getattr(usage, "prompt_tokens", 0), getattr(usage, "completion_tokens", 0))
        choice = response.choices[0] if response.choices else None
        message = getattr(choice, "message", None)
        text = (getattr(message, "content", "") or "").strip()
        if not text:
            raise LLMEmptyResponseError(
                f"finish_reason={getattr(choice, 'finish_reason', None)} "
                f"refusal={getattr(message, 'refusal', None)}"
            )
        return text

    async def generate_research_text(self, prompt: str) -> str:
        # The Responses API's hosted web search; older accounts/models only know the
        # preview tool name, so fall back to it once.
        import openai

        response = None
        for tool in ("web_search", "web_search_preview"):
            try:
                response = await self._client.responses.create(
                    model=self.model,
                    input=prompt,
                    tools=[{"type": tool}],
                    max_output_tokens=self._max_output_tokens,
                )
                break
            except openai.BadRequestError:
                if tool == "web_search_preview":
                    raise
        usage = getattr(response, "usage", None)
        searches = sum(1 for item in getattr(response, "output", None) or [] if getattr(item, "type", "") == "web_search_call")
        self._record_usage(
            "research", getattr(usage, "input_tokens", 0), getattr(usage, "output_tokens", 0), searches
        )
        text = (getattr(response, "output_text", "") or "").strip()
        if not text:
            raise LLMEmptyResponseError(f"status={getattr(response, 'status', None)}")
        return text

    def is_retryable(self, exc: Exception) -> bool:
        import openai

        if isinstance(exc, openai.RateLimitError):
            # Out-of-credit errors arrive as 429s too, but retrying them is pointless.
            return "insufficient_quota" not in str(exc)
        if isinstance(
            exc, (openai.APITimeoutError, openai.APIConnectionError, openai.InternalServerError)
        ):
            return True
        return _message_looks_transient(exc)


# Models that support the API's server-side refusal fallback (another model answers a
# request this one declines). Claude Haiku has none.
_ANTHROPIC_FALLBACK_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-opus-5", "claude-fable-5")
_ANTHROPIC_FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Every prompt ends with the JSON it wants; Claude has no plain JSON mode, and
# ``LLMService._extract_json`` tolerates a stray fence anyway.
_ANTHROPIC_JSON_SYSTEM = (
    "Reply with only the JSON object the user's message asks for: no prose before or after it, "
    "no code fences."
)
_ANTHROPIC_RESEARCH_SYSTEM = (
    "Search the web as needed, then end your reply with the JSON object the user's message asks for."
)
# A search turn that runs long comes back paused; it is sent back to continue at most this often.
_ANTHROPIC_MAX_RESUMES = 3


class AnthropicProvider(_UsageLog):
    name = "anthropic"
    label = "Claude"

    def __init__(
        self,
        api_key: str,
        model: str,
        max_output_tokens: int = 16000,
        effort: str = "",
        max_searches: int = 5,
    ) -> None:
        from anthropic import AsyncAnthropic

        self.model = model
        self.usage = _new_usage_log()
        # Thinking counts toward max_tokens, so this needs more room than the other vendors.
        self._max_output_tokens = max_output_tokens
        self._effort = (effort or "").strip().lower()
        self._max_searches = max(1, max_searches)
        # LLMService retries transient errors itself; one SDK retry handles retry-after.
        self._client = AsyncAnthropic(api_key=api_key, max_retries=1)

    async def _create(self, **kwargs: Any) -> Any:
        if self._effort:
            kwargs["output_config"] = {"effort": self._effort}
        if self.model.startswith(_ANTHROPIC_FALLBACK_MODELS):
            return await self._client.beta.messages.create(
                model=self.model,
                max_tokens=self._max_output_tokens,
                betas=[_ANTHROPIC_FALLBACK_BETA],
                fallbacks="default",
                **kwargs,
            )
        return await self._client.messages.create(model=self.model, max_tokens=self._max_output_tokens, **kwargs)

    def _record(self, response: Any, kind: str) -> None:
        usage = getattr(response, "usage", None)
        server = getattr(usage, "server_tool_use", None)
        self._record_usage(
            kind,
            (getattr(usage, "input_tokens", 0) or 0)
            + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
            + (getattr(usage, "cache_read_input_tokens", 0) or 0),
            getattr(usage, "output_tokens", 0),
            getattr(server, "web_search_requests", 0) or 0,
        )

    @staticmethod
    def _text_of(response: Any) -> str:
        if getattr(response, "stop_reason", None) == "refusal":
            details = getattr(response, "stop_details", None)
            raise LLMEmptyResponseError(f"refusal category={getattr(details, 'category', None)}")
        text = "".join(
            getattr(block, "text", "") or "" for block in getattr(response, "content", None) or []
            if getattr(block, "type", "") == "text"
        ).strip()
        if not text:
            raise LLMEmptyResponseError(f"stop_reason={getattr(response, 'stop_reason', None)}")
        return text

    async def generate_json_text(self, prompt: str) -> str:
        response = await self._create(
            system=_ANTHROPIC_JSON_SYSTEM, messages=[{"role": "user", "content": prompt}]
        )
        self._record(response, "json")
        return self._text_of(response)

    async def generate_research_text(self, prompt: str) -> str:
        tools = [{"type": "web_search_20260318", "name": "web_search", "max_uses": self._max_searches}]
        messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
        response = await self._create(system=_ANTHROPIC_RESEARCH_SYSTEM, messages=messages, tools=tools)
        self._record(response, "research")
        for _ in range(_ANTHROPIC_MAX_RESUMES):
            if getattr(response, "stop_reason", None) != "pause_turn":
                break
            # Send the paused turn back unchanged; the server continues it.
            messages.append({"role": "assistant", "content": response.content})
            response = await self._create(system=_ANTHROPIC_RESEARCH_SYSTEM, messages=messages, tools=tools)
            self._record(response, "research")
        return self._text_of(response)

    def is_retryable(self, exc: Exception) -> bool:
        import anthropic

        if isinstance(exc, (anthropic.APITimeoutError, anthropic.APIConnectionError)):
            return True
        if isinstance(exc, anthropic.APIStatusError):
            # 529 = overloaded.
            return exc.status_code in {429, 500, 502, 503, 504, 529}
        return _message_looks_transient(exc)


def create_provider(settings: Settings) -> Optional[LLMProvider]:
    """Build the configured provider, or return None when it has no API key."""
    provider = (settings.llm_provider or "gemini").strip().lower()
    provider = PROVIDER_ALIASES.get(provider, provider)
    if provider == "gemini":
        if not settings.gemini_api_key:
            logger.info("LLM disabled: LLM_PROVIDER=gemini but GEMINI_API_KEY is not set")
            return None
        return GeminiProvider(
            settings.gemini_api_key,
            settings.gemini_model,
            settings.gemini_thinking_budget,
            settings.llm_max_output_tokens,
        )
    if provider == "openai":
        if not settings.openai_api_key:
            logger.info("LLM disabled: LLM_PROVIDER=openai but OPENAI_API_KEY is not set")
            return None
        return OpenAIProvider(
            settings.openai_api_key, settings.openai_model, settings.llm_max_output_tokens
        )
    if provider == "anthropic":
        if not settings.anthropic_api_key:
            logger.info("LLM disabled: LLM_PROVIDER=anthropic but ANTHROPIC_API_KEY is not set")
            return None
        return AnthropicProvider(
            settings.anthropic_api_key,
            settings.anthropic_model,
            settings.anthropic_max_output_tokens,
            settings.anthropic_effort,
            settings.anthropic_max_searches,
        )
    logger.error(
        "LLM disabled: unknown LLM_PROVIDER=%r (expected one of %s)",
        settings.llm_provider,
        ", ".join(SUPPORTED_PROVIDERS),
    )
    return None
