"""Provider adapters returning validated proposals, never database writes."""

import json
import logging
import os
import re
import time
from typing import TypeVar
from urllib.parse import urlsplit

import httpx
import httpx2
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, ValidationError

from briefready.config import load_settings, model_debug_enabled
from briefready.errors import ModelConfigurationError, ModelOutputError, ModelUnavailableError
from briefready.workflow_metrics import log_provider_attempt, record_model_call, record_provider_attempt, record_token_usage

T = TypeVar("T", bound=BaseModel)
_TRANSIENT_STATUS_CODES = {408, 429, 500, 502, 503, 504}
logger = logging.getLogger(__name__)


def output_schema(schema: dict, *, closed: bool = False) -> dict:
    """Keep the JSON shape while leaving costly constraints to Pydantic."""
    projected = {key: schema[key] for key in ("type", "enum", "required", "$ref") if key in schema}
    for key in ("$defs", "properties"):
        if key in schema:
            projected[key] = {name: output_schema(value, closed=closed) for name, value in schema[key].items()}
    if "items" in schema:
        projected["items"] = output_schema(schema["items"], closed=closed)
    if "anyOf" in schema:
        projected["anyOf"] = [output_schema(option, closed=closed) for option in schema["anyOf"]]
    if isinstance(schema.get("additionalProperties"), dict):
        projected["additionalProperties"] = output_schema(schema["additionalProperties"])
    elif closed and "properties" in projected:
        projected["required"] = list(projected["properties"])
        projected["additionalProperties"] = False
    return projected


def has_open_object(value: object) -> bool:
    if isinstance(value, dict):
        return ((value.get("type") == "object" and (
            "properties" not in value or isinstance(value.get("additionalProperties"), dict)
        )) or any(has_open_object(child) for child in value.values()))
    return isinstance(value, list) and any(has_open_object(child) for child in value)


def json_instruction(schema: dict) -> str:
    return (
        "Return exactly one JSON object matching this schema. Use double quotes and no markdown or prose. "
        "Copy any quoted source text as a JSON string with JSON escaping.\n"
        + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    )


def validated_json(schema: type[T], content: str) -> T:
    """Accept a complete JSON object or a single fenced JSON document."""
    fenced = re.fullmatch(r"\s*```(?:json)?\s*\n(.*?)\n```\s*", content, re.I | re.S)
    return schema.model_validate_json(fenced.group(1) if fenced else content)


def structured_failure(exc: Exception, shape: dict) -> tuple[str, str]:
    """Return only schema-defined paths and standard validation error types."""
    if not isinstance(exc, ValidationError):
        return "invalid response envelope", "Return a nonempty JSON object in the assistant message."

    def schema_fields(node: dict) -> set[str]:
        fields = set(node.get("properties", {}))
        for key in ("properties", "$defs"):
            for child in node.get(key, {}).values():
                fields.update(schema_fields(child))
        for child in [*node.get("anyOf", []), node.get("items")]:
            if isinstance(child, dict):
                fields.update(schema_fields(child))
        return fields

    fields = schema_fields(shape)
    errors = []
    for entry in exc.errors(include_input=False, include_context=False, include_url=False)[:5]:
        path = ".".join(str(part) if isinstance(part, int) or part in fields else "<field>"
                        for part in entry["loc"]) or "response"
        errors.append(f"{path}: {entry['type']}")
    return ", ".join(errors), "Correct these validation failures: " + ", ".join(errors) + "."


def provider_error(
    provider: str, *, status: int | None = None, code: object = None, message: object = None,
    api_key: str, prompt: str,
) -> ModelUnavailableError:
    diagnostic = None
    if model_debug_enabled():
        label = f"{provider} API"
        if status is not None:
            label += f" HTTP {status}"
        if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", code):
            label += f" ({code})"
        detail = message if isinstance(message, str) else ""
        if prompt and prompt in detail:
            detail = detail.replace(prompt, "[request omitted]")
        for value in (api_key, os.getenv("GOOGLE_API_KEY"), os.getenv("GROQ_API_KEY"),
                      os.getenv("AZURE_OPENAI_API_KEY")):
            if value:
                detail = detail.replace(value, "[redacted]")
                label = label.replace(value, "[redacted]")
        detail = re.sub(r"\b(?:gsk_[\w-]+|AIza[\w-]+|Bearer\s+[\w./+=-]+)\b", "[redacted]", detail, flags=re.I)
        label = re.sub(r"\b(?:gsk_[\w-]+|AIza[\w-]+)\b", "[redacted]", label, flags=re.I)
        detail = re.sub(r"(https?://[^\s?#]+)\?[^\s]+", r"\1?[redacted]", detail)
        detail = " ".join(detail.split())
        diagnostic = f"{label}: {detail[:600]}" if detail else label
    return ModelUnavailableError(f"{provider} request failed", diagnostic=diagnostic,
                                 retryable=status is None or status in _TRANSIENT_STATUS_CODES,
                                 code=code if isinstance(code, str) else None)


class GeminiProvider:
    def __init__(self, *, api_key: str | None = None, light_model: str | None = None,
                 reasoning_model: str | None = None, request_timeout: float | None = None,
                 max_output_tokens: int | None = None, minimal_thinking: bool = False) -> None:
        key = api_key or os.getenv("GOOGLE_API_KEY")
        if not key:
            raise ModelConfigurationError("GOOGLE_API_KEY is required for Gemini calls")
        self.light_model = light_model or os.getenv("GEMINI_LIGHT_MODEL")
        self.reasoning_model = reasoning_model or os.getenv("GEMINI_REASONING_MODEL")
        if not self.light_model or not self.reasoning_model:
            raise ModelConfigurationError("Both Gemini model IDs must be configured")
        self.max_attempts = 2 if request_timeout is None else 1
        self.max_output_tokens = max_output_tokens
        self.minimal_thinking = minimal_thinking
        http_options = None if request_timeout is None else types.HttpOptions(
            timeout=round(request_timeout * 1000),
            retry_options=types.HttpRetryOptions(attempts=1),
        )
        self.client = genai.Client(api_key=key, http_options=http_options)
        self.api_key = key
        self.last_token_usage: int | None = None

    def generate(self, prompt: str, schema: type[T], *, reasoning: bool = False) -> T:
        record_model_call()
        self.last_token_usage = None
        model = self.reasoning_model if reasoning else self.light_model
        shape = output_schema(schema.model_json_schema())
        request_prompt = prompt
        native_schema = shape
        for attempt in range(self.max_attempts):
            can_retry = attempt + 1 < self.max_attempts
            try:
                record_provider_attempt()
                response = self.client.models.generate_content(
                    model=model,
                    contents=request_prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_json_schema=native_schema,
                        temperature=0,
                        max_output_tokens=self.max_output_tokens,
                        thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL)
                        if self.minimal_thinking and model.startswith("gemini-3") else None,
                    ),
                )
            except errors.APIError as exc:
                if can_retry and getattr(exc, "code", None) in _TRANSIENT_STATUS_CODES:
                    time.sleep(0.5)
                    continue
                if can_retry and exc.code == 400 and "too many states" in (exc.message or "").casefold():
                    native_schema = None
                    request_prompt = json_instruction(shape) + "\n\n" + prompt
                    continue
                raise provider_error("Gemini", status=exc.code, code=exc.status, message=exc.message,
                                     api_key=self.api_key, prompt=prompt) from exc
            except (httpx.RequestError, httpx2.RequestError) as exc:
                if can_retry:
                    time.sleep(0.5)
                    continue
                raise provider_error("Gemini", code=type(exc).__name__, message=str(exc),
                                     api_key=self.api_key, prompt=prompt) from exc

            try:
                usage = response.usage_metadata
                self.last_token_usage = usage.total_token_count if usage else None
                record_token_usage(self.last_token_usage)
                if response.parsed is not None:
                    return schema.model_validate(response.parsed)
                if response.text:
                    return validated_json(schema, response.text)
            except (ValidationError, ValueError) as exc:
                raise ModelOutputError("Gemini returned an invalid structured response") from exc
            raise ModelOutputError("Gemini returned no structured response")
        raise ModelUnavailableError("Gemini request retries exhausted")


class ChatCompletionsProvider:
    """Shared request, retry, and validation path for OpenAI-compatible APIs."""

    name: str
    endpoint: str
    request_headers: dict[str, str]
    retry_read_timeouts = True

    def __init__(self, *, api_key: str, light_model: str, reasoning_model: str,
                 request_timeout: float | None) -> None:
        self.api_key = api_key
        self.max_attempts = 2 if request_timeout is None else 1
        self.request_timeout = 60 if request_timeout is None else request_timeout
        self.light_model = light_model
        self.reasoning_model = reasoning_model
        self.last_token_usage: int | None = None

    def payload_options(self, model: str, schema: type[T], shape: dict, reasoning: bool) -> dict:
        return {"response_format": {"type": "json_object"}}

    def response_format_fallback(self, code: object, message: object, current: str) -> dict | None:
        return None

    def generate(self, prompt: str, schema: type[T], *, reasoning: bool = False) -> T:
        record_model_call()
        self.last_token_usage = None
        model = self.reasoning_model if reasoning else self.light_model
        shape = output_schema(schema.model_json_schema())
        messages = [
            {
                "role": "system",
                "content": json_instruction(shape),
            },
            {"role": "user", "content": prompt},
        ]
        payload = {"model": model, "messages": messages, **self.payload_options(model, schema, shape, reasoning)}
        for attempt in range(self.max_attempts):
            if attempt:
                time.sleep(0.5)
            can_retry = attempt + 1 < self.max_attempts
            size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())
            started = time.perf_counter()
            outcome = "unknown"
            try:
                record_provider_attempt()
                response = httpx.post(
                    self.endpoint,
                    headers=self.request_headers,
                    json=payload,
                    timeout=self.request_timeout,
                )
                outcome = f"HTTP_{response.status_code}"
            except httpx.RequestError as exc:
                outcome = type(exc).__name__
                if can_retry and (self.retry_read_timeouts or not isinstance(exc, httpx.ReadTimeout)):
                    continue
                logger.warning("%s request failed at the network layer (%s)", self.name, type(exc).__name__)
                raise provider_error(self.name, code=type(exc).__name__, message=str(exc),
                                     api_key=self.api_key, prompt=prompt) from exc
            finally:
                log_provider_attempt(self.name, model, self.endpoint, schema.__name__, attempt + 1,
                                     self.max_attempts, size, (time.perf_counter() - started) * 1000,
                                     self.request_timeout, outcome)

            if response.status_code in _TRANSIENT_STATUS_CODES and can_retry:
                continue
            if response.is_error:
                logger.warning("%s API returned HTTP %d", self.name, response.status_code)
                try:
                    body = response.json()
                except ValueError:
                    body = None
                error = body.get("error") if isinstance(body, dict) else None
                error = error if isinstance(error, dict) else {}
                error_code = error.get("code") or error.get("type")
                if can_retry and response.status_code == 400:
                    fallback = self.response_format_fallback(
                        error_code, error.get("message"), payload.get("response_format", {}).get("type", "text"))
                    if fallback is not None:
                        payload = {key: value for key, value in payload.items() if key != "response_format"}
                        payload.update(fallback)
                        continue
                raise provider_error(self.name, status=response.status_code, code=error_code,
                                     message=error.get("message"),
                                     api_key=self.api_key, prompt=prompt)
            try:
                body = response.json()
                usage = body.get("usage") if isinstance(body, dict) else None
                self.last_token_usage = usage.get("total_tokens") if isinstance(usage, dict) else None
                record_token_usage(self.last_token_usage)
                choice = body["choices"][0]
                message = choice["message"]
                if not isinstance(message, dict):
                    raise ValueError("Invalid model message")
                if choice.get("finish_reason") == "content_filter" or message.get("refusal"):
                    raise ModelOutputError(f"{self.name} declined to return a structured response")
                if choice.get("finish_reason") == "length":
                    if can_retry:
                        retry_message = {**messages[0], "content": messages[0]["content"] + (
                            "\nThe previous response was cut off. Return a complete, compact JSON object. "
                            "Omit optional fields without meaningful values and avoid redundant items."
                        )}
                        payload = {**payload, "messages": [retry_message, messages[1]]}
                        continue
                    raise ModelOutputError(f"{self.name} truncated the {schema.__name__} response")
                content = message["content"]
                if not isinstance(content, str) or not content.strip():
                    raise ValueError("Empty model response")
                return validated_json(schema, content)
            except (KeyError, IndexError, TypeError, ValueError, ValidationError) as exc:
                detail, hint = structured_failure(exc, shape)
                if can_retry:
                    repair = {
                        "role": "system",
                        "content": messages[0]["content"] + "\n" + hint + (
                            "\nFollow the task's evidence rules. Omit optional fields without meaningful values."
                        ),
                    }
                    payload = {**payload, "messages": [repair, messages[1]]}
                    continue
                raise ModelOutputError(
                    f"{self.name} returned an invalid {schema.__name__} response ({detail})"
                ) from exc
        raise ModelUnavailableError(f"{self.name} request retries exhausted")


class GroqProvider(ChatCompletionsProvider):
    name = "Groq"
    endpoint = "https://api.groq.com/openai/v1/chat/completions"

    def __init__(self, *, api_key: str | None = None, light_model: str | None = None,
                 reasoning_model: str | None = None, request_timeout: float | None = None) -> None:
        key = api_key or os.getenv("GROQ_API_KEY")
        if not key:
            raise ModelConfigurationError("GROQ_API_KEY is required for Groq calls")
        light = light_model or os.getenv("GROQ_LIGHT_MODEL")
        reasoning = reasoning_model or os.getenv("GROQ_REASONING_MODEL")
        if not light or not reasoning:
            raise ModelConfigurationError("Both Groq model IDs must be configured")
        super().__init__(api_key=key, light_model=light, reasoning_model=reasoning, request_timeout=request_timeout)
        self.request_headers = {"Authorization": f"Bearer {key}"}

    def payload_options(self, model: str, schema: type[T], shape: dict, reasoning: bool) -> dict:
        options = {"response_format": {"type": "json_object"}, "temperature": 0}
        if model in {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}:
            options["include_reasoning"] = False
            if not reasoning:
                options["reasoning_effort"] = "low"
            if not has_open_object(shape):
                options["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": schema.__name__, "strict": True,
                                    "schema": output_schema(shape, closed=True)},
                }
        return options

    def response_format_fallback(self, code: object, message: object, current: str) -> dict | None:
        return {"response_format": {"type": "text"}} if code == "json_validate_failed" else None


class AzureOpenAIProvider(ChatCompletionsProvider):
    name = "Azure OpenAI"
    retry_read_timeouts = False

    def __init__(self, *, request_timeout: float | None = None, light_model: str | None = None) -> None:
        key = os.getenv("AZURE_OPENAI_API_KEY", "").strip()
        light = light_model or os.getenv("AZURE_OPENAI_LIGHT_DEPLOYMENT", "").strip()
        reasoning = os.getenv("AZURE_OPENAI_REASONING_DEPLOYMENT", "").strip() or light
        endpoint = os.getenv("AZURE_OPENAI_ENDPOINT", "").strip().rstrip("/")
        if not key or not light or not endpoint:
            raise ModelConfigurationError(
                "AZURE_OPENAI_API_KEY, AZURE_OPENAI_ENDPOINT, and AZURE_OPENAI_LIGHT_DEPLOYMENT are required")
        try:
            url = urlsplit(endpoint)
            valid = (url.scheme == "https" and url.hostname and url.username is None and url.password is None
                     and not url.query and not url.fragment and url.path in {"", "/openai/v1"})
        except ValueError:
            valid = False
        if not valid:
            raise ModelConfigurationError("AZURE_OPENAI_ENDPOINT must be an HTTPS resource URL or its /openai/v1 base URL")
        super().__init__(api_key=key, light_model=light, reasoning_model=reasoning, request_timeout=request_timeout)
        base = endpoint if url.path else f"{endpoint}/openai/v1"
        self.endpoint = f"{base}/chat/completions"
        self.request_headers = {"api-key": key}
        read_timeout = 25.0 if request_timeout is None else request_timeout
        self.request_timeout = httpx.Timeout(read_timeout, connect=min(5.0, read_timeout))

    def response_format_fallback(self, code: object, message: object, current: str) -> dict | None:
        if current == "json_object" and isinstance(message, str) and re.search(
            r"response_format.{0,120}(?:unsupported|not supported)|(?:unsupported|not supported).{0,120}response_format",
            message, re.I,
        ):
            return {}
        return None


class AzurePrimaryNLUProvider(AzureOpenAIProvider):
    def payload_options(self, model: str, schema: type[T], shape: dict, reasoning: bool) -> dict:
        return {"reasoning_effort": "none", "max_completion_tokens": 4096,
                "response_format": {"type": "json_schema", "json_schema": {
                    "name": schema.__name__, "strict": True, "schema": output_schema(shape, closed=True),
                }}}


def model_provider_from_env(*, request_timeout: float | None = None) -> AzureOpenAIProvider:
    """Create the Azure provider used by application workflows."""
    load_settings()
    if os.getenv("API_PROVIDER", "azure").strip().lower() != "azure":
        raise ModelConfigurationError("BriefReady requires API_PROVIDER=azure")
    return AzureOpenAIProvider(request_timeout=request_timeout)


def post_primary_provider(stage: str, *, request_timeout: float | None = None) -> AzureOpenAIProvider:
    provider = model_provider_from_env() if request_timeout is None else model_provider_from_env(request_timeout=request_timeout)
    if stage == "verification" and isinstance(provider, AzureOpenAIProvider):
        provider.max_attempts = 1
    return provider
