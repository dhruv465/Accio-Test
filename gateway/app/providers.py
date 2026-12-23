"""Talks to one LLM provider. All of ours speak the OpenAI chat format, with small differences."""

import json
import re
from collections.abc import AsyncIterator

import httpx
import orjson

from .config import Model, ProviderConfig

# Longest silence we accept from a provider: before the reply, or between streamed chunks.
TIMEOUT = httpx.Timeout(20.0, connect=3.0)


# With a spending cap, only these fields are sent. fal passes requests to OpenRouter, where other
# fields can switch on extras that cost more, such as a dearer model or a web search.
CAPPED_FIELDS = {
    *("model", "messages", "stream", "stream_options", "max_tokens", "max_completion_tokens"),
    *("temperature", "top_p", "stop", "seed", "frequency_penalty", "presence_penalty"),
    *("tools", "tool_choice", "parallel_tool_calls", "response_format", "reasoning_effort"),
}
CAPPED_REPLY_TOKENS = 4096  # when the caller sets no limit, so that the cost has one

RETRYABLE_STATUSES = {429, 500, 502, 503, 504}


class ProviderError(Exception):
    """A provider call failed.

    retryable: a second try on the same provider could work.
    retry_after: how many seconds the provider asked us to wait, if it said.
    caller_fault: the request itself is bad, so no provider would accept it.
    usage: set only when the provider itself is fine, so the breaker ignores the failure. Holds
        the tokens we still pay for if it gave an empty answer, or nothing if we never called it.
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
    def __init__(self, config: ProviderConfig, client: httpx.AsyncClient, cap=None):
        self.name = config.name
        self.cap = cap  # a SpendCap, or None
        self.config = config
        self.client = client

    def build_body(self, request: dict, model: Model) -> dict:
        body = {**model.defaults, **request, "model": model.name}

        limit = body.pop("max_completion_tokens", None) or body.get("max_tokens")
        body.pop("max_tokens", None)
        if limit is not None:
            body[self.config.max_tokens_field] = limit
        if self.cap:
            body = {k: v for k, v in body.items() if k in CAPPED_FIELDS}
            body.setdefault(self.config.max_tokens_field, CAPPED_REPLY_TOKENS)

        if body.get("stream"):
            # Always ask for usage: budgets need the provider's own token counts.
            body["stream_options"] = {"include_usage": True}
        else:
            body.pop("stream_options", None)

        # Apps send earlier answers back as they got them, maybe from another provider.
        body["messages"] = [_clean_answer(m) for m in body["messages"]]
        if self.name == "gemini":
            body["messages"] = [_with_signature(m) for m in body["messages"]]
        else:
            # Gemini adds "extra_content" to tool calls. Other providers reject it, so
            # drop it when a conversation moves to one of them.
            body["messages"] = [_without_extra_content(m) for m in body["messages"]]
        return body

    async def _send(self, body: dict, model: Model, stream: bool) -> tuple[httpx.Response, int]:
        """Returns the response, and the money held for it if this provider has a cap."""
        request = self.client.build_request(
            "POST",
            f"{self.config.base_url}/chat/completions",
            json=body,
            headers={"Authorization": f"{self.config.auth_scheme} {self.config.api_key}"},
            timeout=TIMEOUT,
        )
        held = 0
        if self.cap:
            if any(t.get("type") != "function" for t in body.get("tools") or []):
                raise ProviderError(f"{self.name}: only function tools are allowed", usage={})
            limit = body[self.config.max_tokens_field]
            limit = limit if type(limit) is int and limit > 0 else CAPPED_REPLY_TOKENS
            held = await self.cap.hold(request.content, limit, model)
        try:
            response = await self.client.send(request, stream=stream)
        except httpx.HTTPError as exc:
            # A timeout already cost the caller a long wait, so move on instead of retrying.
            retryable = not isinstance(exc, httpx.TimeoutException)
            if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                self._settle(held, None, model)  # it never got the request
            raise ProviderError(f"{self.name}: {type(exc).__name__}", retryable) from exc
        if response.status_code != 200:
            self._settle(held, None, model)  # a refused request is not billed
            reason = await _error_code(response)
            # 400, 413 and 422 mean the request itself is bad. Others (401, 404, 429, 5xx)
            # are about this provider, so another one may still work.
            raise ProviderError(
                f"{self.name}: HTTP {response.status_code}{reason}",
                retryable=response.status_code in RETRYABLE_STATUSES,
                retry_after=_seconds(response.headers.get("retry-after")),
                caller_fault=response.status_code in (400, 413, 422),
            )
        return response, held

    def _settle(self, held: int, usage: dict | None, model: Model) -> None:
        if self.cap:
            self.cap.settle(held, usage, model)

    async def complete(self, request: dict, model: Model) -> dict:
        response, held = await self._send(self.build_body(request, model), model, stream=False)
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError(f"{self.name}: reply was not JSON") from exc
        if isinstance(data, dict) and data.get("usage"):
            self._settle(held, data["usage"], model)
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
        response, held = await self._send(self.build_body(request, model), model, stream=True)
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
                if chunk.get("usage"):
                    self._settle(held, chunk["usage"], model)
                    held = 0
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


def _clean_answer(message: dict) -> dict:
    """Keep only the fields of an earlier answer that every provider accepts.

    fal adds "refusal": null, for example, and Gemini refuses the whole chat because of it.
    """
    if message.get("role") != "assistant":
        return message
    keep = ("role", "name", "tool_calls", "function_call")
    content = message.get("content") or message.get("refusal")
    return {**{k: message[k] for k in keep if message.get(k)}, "content": content}


def _with_signature(message: dict) -> dict:
    """Gemini signs its tool calls, and refuses a conversation where the signature is missing.

    When another provider made the call there is none, so we send the value Google gives for this:
    https://ai.google.dev/gemini-api/docs/generate-content/thought-signatures
    """
    calls = message.get("tool_calls")
    # Gemini signs only the first of several calls, so one signature is enough.
    if not calls or any(c.get("extra_content") for c in calls):
        return message
    signature = {"google": {"thought_signature": "skip_thought_signature_validator"}}
    return {**message, "tool_calls": [{**calls[0], "extra_content": signature}, *calls[1:]]}


def _without_extra_content(message: dict) -> dict:
    if not message.get("tool_calls"):
        return message
    calls = [{k: v for k, v in c.items() if k != "extra_content"} for c in message["tool_calls"]]
    return {**message, "tool_calls": calls}
