from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Protocol

import anthropic
import httpx
from pydantic import BaseModel, ValidationError

from app.config import Settings

logger = logging.getLogger(__name__)


class LLMError(Exception):
    def __init__(self, message: str, *, retryable: bool = True, attempts: int = 0) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.attempts = attempts


def _extract_json(value: str) -> dict[str, Any]:
    text = value.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise LLMError("The model did not return valid JSON.")
    candidate = text[start : end + 1]
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        cleaned = re.sub(r",\s*([}\]])", r"\1", candidate)
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise LLMError(f"The model returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LLMError("The model returned JSON that is not an object.")
    return parsed


class LLMClient(Protocol):
    """What the analysis pipeline needs from a model: structured JSON and a health check."""

    last_attempts: int

    @property
    def enabled(self) -> bool: ...

    @property
    def provider(self) -> str: ...

    @property
    def model_name(self) -> str: ...

    async def available(self) -> bool: ...

    async def json(
        self,
        system: str,
        prompt: str,
        *,
        temperature: float = 0.1,
        schema: type[BaseModel] | None = None,
        operation: str = "llm_json",
        max_retries: int | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]: ...


class OllamaClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.last_attempts = 0

    @property
    def enabled(self) -> bool:
        return self.settings.llm_provider.casefold() not in {"none", "off", "disabled"}

    @property
    def provider(self) -> str:
        return "ollama" if self.enabled else "none"

    @property
    def model_name(self) -> str:
        return self.settings.ollama_model

    async def models(self) -> list[str]:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"{self.settings.ollama_base_url.rstrip('/')}/api/tags")
            response.raise_for_status()
            payload = response.json()
        return [str(item.get("name")) for item in payload.get("models", []) if item.get("name")]

    async def available(self) -> bool:
        if not self.enabled:
            return False
        try:
            models = await self.models()
        except Exception:
            return False
        wanted = self.settings.ollama_model.casefold()
        return any(
            name.casefold() == wanted or name.casefold().startswith(f"{wanted}:") for name in models
        )

    async def chat(
        self,
        system: str,
        prompt: str,
        *,
        json_mode: bool = True,
        temperature: float = 0.1,
        json_schema: dict[str, Any] | None = None,
        max_tokens: int | None = None,
    ) -> str:
        if not self.enabled:
            raise LLMError("LLM provider is disabled.", retryable=False)
        payload: dict[str, Any] = {
            "model": self.settings.ollama_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "stream": False,
            "options": {
                "temperature": temperature,
                "num_ctx": self.settings.ollama_num_ctx,
                "num_predict": max_tokens or self.settings.ollama_max_predict,
            },
        }
        if json_mode:
            payload["format"] = json_schema or "json"
        if "qwen3" in self.settings.ollama_model.casefold():
            payload["think"] = False
        url = f"{self.settings.ollama_base_url.rstrip('/')}/api/chat"
        timeout = float(self.settings.ollama_timeout_seconds)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await asyncio.wait_for(
                    client.post(url, json=payload),
                    timeout=timeout + 10.0,
                )
                response.raise_for_status()
                data = response.json()
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise LLMError(
                f"Ollama did not respond within {int(timeout)} seconds. "
                "Try a smaller model or increase OLLAMA_TIMEOUT_SECONDS.",
                retryable=False,
            ) from exc
        except httpx.HTTPStatusError as exc:
            detail = str(exc) or type(exc).__name__
            retryable = exc.response.status_code in {408, 429} or exc.response.status_code >= 500
            raise LLMError(f"Ollama request failed: {detail}", retryable=retryable) from exc
        except httpx.HTTPError as exc:
            detail = str(exc) or type(exc).__name__
            raise LLMError(f"Ollama request failed: {detail}") from exc
        content = (data.get("message") or {}).get("content", "")
        if not content:
            raise LLMError("Ollama returned an empty response.")
        return str(content)

    async def json(
        self,
        system: str,
        prompt: str,
        *,
        temperature: float = 0.1,
        schema: type[BaseModel] | None = None,
        operation: str = "llm_json",
        max_retries: int | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        retries = self.settings.ollama_max_retries if max_retries is None else max(0, max_retries)
        attempts = 1 + min(retries, 3)
        json_schema = schema.model_json_schema() if schema is not None else None
        last_error: LLMError | None = None
        for attempt in range(1, attempts + 1):
            try:
                content = await self.chat(
                    system,
                    prompt,
                    json_mode=True,
                    temperature=temperature,
                    json_schema=json_schema,
                    max_tokens=max_tokens,
                )
                data = _extract_json(content)
                if schema is not None:
                    try:
                        data = schema.model_validate(data).model_dump()
                    except ValidationError as exc:
                        raise LLMError(
                            f"The model returned JSON that did not match the expected schema: {exc}",
                            retryable=True,
                        ) from exc
                self.last_attempts = attempt
                logger.info(
                    "llm_json_succeeded",
                    extra={
                        "operation": operation,
                        "attempt": attempt,
                        "model": self.settings.ollama_model,
                    },
                )
                return data
            except LLMError as exc:
                exc.attempts = attempt
                last_error = exc
                self.last_attempts = attempt
                retryable = exc.retryable and attempt < attempts
                logger.warning(
                    "llm_json_attempt_failed",
                    extra={
                        "operation": operation,
                        "attempt": attempt,
                        "max_attempts": attempts,
                        "retryable": retryable,
                        "error": str(exc),
                        "model": self.settings.ollama_model,
                    },
                )
                if not retryable:
                    break
                backoff = max(0.0, self.settings.ollama_retry_backoff_seconds) * attempt
                if backoff:
                    await asyncio.sleep(backoff)
        error = last_error or LLMError("LLM JSON request failed.")
        raise LLMError(
            f"LLM JSON request failed after {error.attempts} attempt(s): {error}",
            retryable=False,
            attempts=error.attempts,
        ) from error


# Server-side refusal fallback: if Claude declines, the API retries on a fallback model
# chosen by the refusal category, in the same request.
CLAUDE_FALLBACK_BETA = "server-side-fallback-2026-07-01"
ANTHROPIC_KEY_PATTERN = re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,300}")
_AVAILABILITY_TTL_SECONDS = 600.0


def anthropic_key_looks_valid(api_key: str) -> bool:
    return bool(ANTHROPIC_KEY_PATTERN.fullmatch(api_key))


def _anthropic_error(exc: Exception, model: str) -> LLMError:
    """Map an SDK error to an LLMError with a readable message; never include the key."""
    if isinstance(exc, anthropic.AuthenticationError):
        return LLMError("Anthropic rejected the API key.", retryable=False)
    if isinstance(exc, anthropic.PermissionDeniedError):
        return LLMError(f"This API key is not allowed to use {model}.", retryable=False)
    if isinstance(exc, anthropic.NotFoundError):
        return LLMError(f"{model} is not available to this API key.", retryable=False)
    if isinstance(exc, anthropic.RateLimitError):
        return LLMError("Anthropic is rate limiting this API key; try again shortly.")
    if isinstance(exc, anthropic.BadRequestError):
        return LLMError(f"Anthropic refused the request: {exc.message}", retryable=False)
    if isinstance(exc, anthropic.APITimeoutError):
        return LLMError("Claude did not respond in time.")
    if isinstance(exc, anthropic.APIConnectionError):
        return LLMError("Could not reach the Anthropic API.")
    if isinstance(exc, anthropic.APIStatusError):
        return LLMError(
            f"Anthropic request failed ({exc.status_code}).",
            retryable=exc.status_code >= 500 or exc.status_code == 529,
        )
    return LLMError(f"Claude request failed: {type(exc).__name__}")


class ClaudeClient:
    """Claude through the Anthropic API, using the caller's own API key."""

    def __init__(self, settings: Settings, api_key: str) -> None:
        self.settings = settings
        self.last_attempts = 0
        self._api_key = api_key
        self._client: anthropic.AsyncAnthropic | None = None
        self._available: tuple[float, bool] | None = None

    def __repr__(self) -> str:  # Keep the key out of logs and tracebacks.
        return f"ClaudeClient(model={self.model_name!r})"

    @property
    def enabled(self) -> bool:
        return bool(self._api_key)

    @property
    def provider(self) -> str:
        return "anthropic"

    @property
    def model_name(self) -> str:
        return self.settings.claude_model

    def _sdk(self) -> anthropic.AsyncAnthropic:
        if self._client is None:
            self._client = anthropic.AsyncAnthropic(
                api_key=self._api_key,
                timeout=float(self.settings.claude_timeout_seconds),
                max_retries=2,
            )
        return self._client

    async def verify(self) -> None:
        """Check that the key works and can use the configured model; raises LLMError."""
        try:
            await self._sdk().models.retrieve(self.model_name, timeout=15.0)
        except anthropic.AnthropicError as exc:
            raise _anthropic_error(exc, self.model_name) from exc

    async def available(self) -> bool:
        if not self.enabled:
            return False
        now = time.monotonic()
        if self._available and now - self._available[0] < _AVAILABILITY_TTL_SECONDS:
            return self._available[1]
        try:
            await self.verify()
            ok = True
        except LLMError:
            ok = False
        self._available = (now, ok)
        return ok

    async def _request(
        self, system: str, prompt: str, schema: type[BaseModel] | None, max_tokens: int | None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": self.model_name,
            "max_tokens": max(max_tokens or 0, 16000),
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
            "output_config": {"effort": self.settings.claude_effort},
            "betas": [CLAUDE_FALLBACK_BETA],
            "fallbacks": "default",
        }
        try:
            if schema is not None:
                response: Any = await self._sdk().beta.messages.parse(
                    output_format=schema, **params
                )
            else:
                response = await self._sdk().beta.messages.create(**params)
        except ValidationError as exc:
            raise LLMError(
                f"The model returned JSON that did not match the expected schema: {exc}"
            ) from exc
        except anthropic.AnthropicError as exc:
            raise _anthropic_error(exc, self.model_name) from exc
        if response.stop_reason == "refusal":
            details = response.stop_details
            category = getattr(details, "category", None) or "unspecified"
            raise LLMError(f"Claude declined this request ({category}).", retryable=False)
        if response.stop_reason == "max_tokens":
            raise LLMError("Claude's answer was cut off before it finished.", retryable=False)
        if schema is not None:
            parsed = response.parsed_output
            if parsed is None:
                raise LLMError("Claude did not return the expected JSON.")
            return schema.model_validate(parsed.model_dump()).model_dump()
        text = "".join(block.text for block in response.content if block.type == "text")
        return _extract_json(text)

    async def json(
        self,
        system: str,
        prompt: str,
        *,
        temperature: float = 0.1,
        schema: type[BaseModel] | None = None,
        operation: str = "llm_json",
        max_retries: int | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        # Claude takes no temperature on current models; the argument is accepted and ignored.
        del temperature
        if not self.enabled:
            raise LLMError("No Anthropic API key is set.", retryable=False)
        retries = self.settings.ollama_max_retries if max_retries is None else max(0, max_retries)
        attempts = 1 + min(retries, 3)
        last_error: LLMError | None = None
        for attempt in range(1, attempts + 1):
            try:
                data = await self._request(system, prompt, schema, max_tokens)
            except ValidationError as exc:
                last_error = LLMError(
                    f"The model returned JSON that did not match the expected schema: {exc}"
                )
            except LLMError as exc:
                last_error = exc
            else:
                self.last_attempts = attempt
                logger.info(
                    "llm_json_succeeded",
                    extra={"operation": operation, "attempt": attempt, "model": self.model_name},
                )
                return data
            last_error.attempts = attempt
            self.last_attempts = attempt
            retryable = last_error.retryable and attempt < attempts
            logger.warning(
                "llm_json_attempt_failed",
                extra={
                    "operation": operation,
                    "attempt": attempt,
                    "max_attempts": attempts,
                    "retryable": retryable,
                    "error": str(last_error),
                    "model": self.model_name,
                },
            )
            if not retryable:
                break
        error = last_error or LLMError("LLM JSON request failed.")
        raise LLMError(
            f"LLM JSON request failed after {error.attempts} attempt(s): {error}",
            retryable=False,
            attempts=error.attempts,
        ) from error


def build_llm(settings: Settings, api_key: str | None = None) -> LLMClient:
    """A user's own Anthropic key wins; otherwise the server's configured provider."""
    if api_key:
        return ClaudeClient(settings, api_key)
    if settings.llm_provider.casefold() == "anthropic":
        return ClaudeClient(settings, settings.anthropic_api_key.strip())
    return OllamaClient(settings)
