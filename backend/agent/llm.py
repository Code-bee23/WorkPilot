"""Groq LLM client wrapper with native function/tool calling and error handling."""

from abc import ABC, abstractmethod
import json
import logging
from typing import Any, Sequence

import groq
from pydantic import BaseModel, Field

from backend.config import Settings, get_settings

logger = logging.getLogger("workpilot.llm")


class LLMError(Exception):
    """Base error raised for LLM execution failures."""


class LLMConfigurationError(LLMError):
    """Raised when Groq API key or model configuration is missing."""


class LLMTimeoutError(LLMError):
    """Raised when the Groq API call times out."""


class LLMRateLimitError(LLMError):
    """Raised when Groq API rate limits are exceeded."""


class ToolCallRequest(BaseModel):
    """Normalized tool call emitted by the LLM."""

    id: str
    name: str
    arguments_raw: str = "{}"
    arguments: dict[str, Any] = Field(default_factory=dict)
    parse_error: str | None = None


class LLMResult(BaseModel):
    """Normalized completion response returned by an LLM client."""

    content: str | None = None
    tool_calls: list[ToolCallRequest] = Field(default_factory=list)
    finish_reason: str | None = None
    model: str
    usage: dict[str, int] | None = None


class BaseLLMClient(ABC):
    """Abstract interface for tool-calling LLM clients."""

    @property
    @abstractmethod
    def model_name(self) -> str:
        """Return configured model identifier."""

    @abstractmethod
    def complete(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] | None = None,
        tool_choice: str = "auto",
        temperature: float = 0.1,
    ) -> LLMResult:
        """Generate a chat completion with optional native tool calling."""


def _parse_tool_arguments(raw_args: str | None) -> tuple[dict[str, Any], str | None]:
    """Safely parse raw JSON tool-call arguments into a dictionary."""
    if not raw_args or not raw_args.strip():
        return {}, None
    try:
        parsed = json.loads(raw_args)
    except json.JSONDecodeError as exc:
        return {}, f"Invalid JSON arguments: {exc.msg}"

    if not isinstance(parsed, dict):
        return {}, "Tool arguments must decode to a JSON object."

    return parsed, None


class GroqLLMClient(BaseLLMClient):
    """Groq API client implementing native OpenAI-compatible tool calling."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: Any | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._injected_client = client
        self._client: Any | None = client

    @property
    def model_name(self) -> str:
        """Return the configured Groq model from environment settings."""
        return self._settings.groq_model

    def _get_client(self) -> Any:
        """Lazily construct the Groq SDK client after verifying configuration."""
        if self._client is not None:
            return self._client

        if not self._settings.is_groq_configured:
            raise LLMConfigurationError(
                "Groq API is not configured. Set GROQ_API_KEY and GROQ_MODEL in your environment."
            )

        self._client = groq.Groq(
            api_key=self._settings.groq_api_key,
            timeout=self._settings.groq_timeout_seconds,
        )
        return self._client

    def complete(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] | None = None,
        tool_choice: str = "auto",
        temperature: float = 0.1,
    ) -> LLMResult:
        """Execute a Groq chat completion request with native tool calling."""
        client = self._get_client()
        request_kwargs: dict[str, Any] = {
            "model": self.model_name,
            "messages": list(messages),
            "temperature": temperature,
            "timeout": self._settings.groq_timeout_seconds,
        }
        if tools:
            request_kwargs["tools"] = list(tools)
            request_kwargs["tool_choice"] = tool_choice

        try:
            completion = client.chat.completions.create(**request_kwargs)
        except groq.APITimeoutError as exc:
            logger.warning("Groq API request timed out for model=%s", self.model_name)
            raise LLMTimeoutError("Groq API request timed out. Please try again.") from exc
        except groq.RateLimitError as exc:
            logger.warning("Groq API rate limit hit for model=%s", self.model_name)
            raise LLMRateLimitError(
                "Groq API rate limit reached. Please wait briefly and try again."
            ) from exc
        except groq.AuthenticationError as exc:
            logger.error("Groq API authentication failed")
            raise LLMConfigurationError(
                "Groq API authentication failed. Verify GROQ_API_KEY."
            ) from exc
        except groq.APIConnectionError as exc:
            logger.warning("Groq API connection error")
            raise LLMError("Unable to reach Groq API service.") from exc
        except groq.APIStatusError as exc:
            status_code = getattr(exc, "status_code", "unknown")
            logger.warning("Groq API returned status %s", status_code)
            if status_code == 413:
                raise LLMRateLimitError(
                    "Groq request token/payload limit exceeded (413). "
                    "Try a narrower query or start a new conversation."
                ) from exc
            raise LLMError(
                f"Groq API error (status {status_code})."
            ) from exc
        except groq.GroqError as exc:
            logger.warning("Groq SDK error: %s", type(exc).__name__)
            raise LLMError("Groq API request failed.") from exc

        if not getattr(completion, "choices", None):
            raise LLMError("Groq API returned an empty choices list.")

        choice = completion.choices[0]
        message = choice.message
        raw_tool_calls = getattr(message, "tool_calls", None) or []

        parsed_calls: list[ToolCallRequest] = []
        for tc in raw_tool_calls:
            fn = tc.function
            raw_args = getattr(fn, "arguments", None) or "{}"
            args_dict, parse_error = _parse_tool_arguments(raw_args)
            parsed_calls.append(
                ToolCallRequest(
                    id=tc.id,
                    name=fn.name,
                    arguments_raw=raw_args,
                    arguments=args_dict,
                    parse_error=parse_error,
                )
            )

        usage_obj = getattr(completion, "usage", None)
        usage_dict = None
        if usage_obj is not None:
            usage_dict = {
                "prompt_tokens": int(getattr(usage_obj, "prompt_tokens", 0) or 0),
                "completion_tokens": int(getattr(usage_obj, "completion_tokens", 0) or 0),
                "total_tokens": int(getattr(usage_obj, "total_tokens", 0) or 0),
            }

        return LLMResult(
            content=getattr(message, "content", None),
            tool_calls=parsed_calls,
            finish_reason=getattr(choice, "finish_reason", None),
            model=getattr(completion, "model", None) or self.model_name,
            usage=usage_dict,
        )
