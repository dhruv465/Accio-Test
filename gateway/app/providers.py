"""Talks to one LLM provider. All of ours speak the OpenAI chat format, with small differences."""

import json
import re
from collections.abc import AsyncIterator

import httpx
import orjson

from .config import Model, ProviderConfig

# Longest silence we accept from a provider: before the reply, or between streamed chunks.
TIMEOUT = httpx.Timeout(20.0, connect=3.0)


RETRYABLE_STATUSES = {429, 500, 502, 503, 504}


class ProviderError(Exception):
    """A provider call failed.

    retryable: a second try on the same provider could work.
    retry_after: how many seconds the provider asked us to wait, if it said.
    caller_fault: the request itself is bad, so no provider would accept it.
    usage: tokens we still pay for. Set only when the provider worked but gave an empty answer.
    """

    def __init__(
        self,
        message: str,
        retryable: bool = False,
        retry_after: float | None = None,
        caller_fault: bool = False,
        usage: dict | None = None,
    ):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after
        self.caller_fault = caller_fault
        self.usage = usage


class Provider:
    def __init__(self, config: ProviderConfig, client: httpx.AsyncClient):
        self.name = config.name
        self.config = config
        self.client = client

    def build_body(self, request: dict, model: Model) -> dict:
        body = {**model.defaults, **request, "model": model.name}

        limit = body.pop("max_completion_tokens", None) or body.get("max_tokens")
        body.pop("max_tokens", None)
        if limit is not None:
            body[self.config.max_tokens_field] = limit

        if body.get("stream"):
            # Always ask for usage: budgets need the provider's own token counts.
            body["stream_options"] = {"include_usage": True}
        else:
            body.pop("stream_options", None)

        if self.name != "gemini":
            # Gemini adds "extra_content" to tool calls. Other providers reject it, so
            # drop it when a conversation moves to one of them.
            body["messages"] = [_without_extra_content(m) for m in body["messages"]]
        return body

    async def _send(self, body: dict, stream: bool) -> httpx.Response:
        request = self.client.build_request(
            "POST",
            f"{self.config.base_url}/chat/completions",
            json=body,
            headers={"Authorization": f"Bearer {self.config.api_key}"},
            timeout=TIMEOUT,
        )
        try:
            response = await self.client.send(request, stream=stream)
        except httpx.HTTPError as exc:
            # A timeout already cost the caller a long wait, so move on instead of retrying.
            retryable = not isinstance(exc, httpx.TimeoutException)
            raise ProviderError(f"{self.name}: {type(exc).__name__}", retryable) from exc
        if response.status_code != 200:
            reason = await _error_code(response)
            # 400, 413 and 422 mean the request itself is bad. Others (401, 404, 429, 5xx)
            # are about this provider, so another one may still work.
            raise ProviderError(
                f"{self.name}: HTTP {response.status_code}{reason}",
                retryable=response.status_code in RETRYABLE_STATUSES,
                retry_after=_seconds(response.headers.get("retry-after")),
                caller_fault=response.status_code in (400, 413, 422),
            )
        return response

    async def complete(self, request: dict, model: Model) -> dict:
        response = await self._send(self.build_body(request, model), stream=False)
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError(f"{self.name}: reply was not JSON") from exc
        if not isinstance(data, dict) or not data.get("choices"):
            raise ProviderError(f"{self.name}: reply had no choices")
        if not any(has_answer(choice.get("message")) for choice in data["choices"]):
            raise self.empty_answer(data.get("usage"))
        return data

    def empty_answer(self, usage: dict | None) -> ProviderError:
        """Models that think first can use up the token limit before they write anything."""
        return ProviderError(f"{self.name}: empty answer", usage=usage or {})

    async def stream(self, request: dict, model: Model) -> AsyncIterator[dict]:
        """Yield parsed chunks. Raises ProviderError if the stream breaks or ends early."""
        response = await self._send(self.build_body(request, model), stream=True)
        try:
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                chunk = orjson.loads(data)
                if "error" in chunk:
                    raise ProviderError(f"{self.name}: error inside the stream")
                yield chunk
            raise ProviderError(f"{self.name}: stream ended early")
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError(f"{self.name}: {type(exc).__name__}") from exc
        finally:
            await response.aclose()


def has_answer(message: dict | None) -> bool:
    """For a whole message or one streamed piece."""
    message = message or {}
    return any(message.get(k) for k in ("content", "tool_calls", "function_call", "refusal"))


async def _error_code(response: httpx.Response) -> str:
    """The provider's short error code, such as " insufficient_quota".

    We skip the error message, because it can repeat parts of the prompt.
    """
    try:
        data = json.loads(await response.aread())
        data = data[0] if isinstance(data, list) else data  # Gemini wraps it in a list
        error = data["error"]
        codes = [error.get(field) for field in ("status", "code", "type")]
    except (httpx.HTTPError, ValueError, LookupError, TypeError, AttributeError):
        return ""
    finally:
        await response.aclose()
    return next((f" {c}" for c in codes if re.fullmatch(r"[A-Za-z_]{1,50}", str(c or ""))), "")


def _seconds(header: str | None) -> float | None:
    try:
        return max(0.0, float(header))
    except (TypeError, ValueError):
        return None  # missing, or a date, which LLM providers do not send


def _without_extra_content(message: dict) -> dict:
    if not message.get("tool_calls"):
        return message
    calls = [{k: v for k, v in c.items() if k != "extra_content"} for c in message["tool_calls"]]
    return {**message, "tool_calls": calls}
