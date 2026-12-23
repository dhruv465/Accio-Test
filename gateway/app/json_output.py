"""Checks a reply against the JSON schema the caller asked for in `response_format`."""

import json

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable

from .errors import GatewayError, bad_request

MAX_ERRORS = 5

REPAIR = """Your last reply did not pass the JSON check:
{problem}
Reply again with the corrected JSON only: no explanation and no code fences."""


def get_validator(body: dict) -> Draft202012Validator | None:
    """None when the caller did not ask for JSON."""
    wanted = body.get("response_format")
    kind = wanted.get("type") if isinstance(wanted, dict) else None
    if kind == "json_object":
        schema = {"type": "object"}
    elif kind == "json_schema":
        inner = wanted.get("json_schema")
        schema = inner.get("schema") if isinstance(inner, dict) else None
        if not isinstance(schema, dict):
            raise bad_request("'response_format.json_schema.schema' must be an object.")
    else:
        return None
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise bad_request(f"The JSON schema is not valid: {exc.message[:200]}") from None
    # An empty registry stops a "$ref" from making the gateway download a URL.
    return Draft202012Validator(schema, registry=Registry())


def find_problem(reply: dict, validator: Draft202012Validator) -> str | None:
    """What is wrong with the reply, in words the model can act on. None if it is fine."""
    for choice in reply["choices"]:
        message = choice.get("message") or {}
        if message.get("tool_calls") or message.get("refusal"):
            continue  # not an answer yet, so there is nothing to check
        try:
            value = json.loads(message.get("content") or "")
        except ValueError:
            return "- The reply is not valid JSON."
        try:
            errors = [
                f"- {error.json_path}: {error.message[:200]}"
                for error, _ in zip(validator.iter_errors(value), range(MAX_ERRORS), strict=False)
            ]
        except Unresolvable:
            raise bad_request("The JSON schema has a '$ref' that cannot be resolved.") from None
        if errors:
            return "\n".join(errors)
    return None


def repair_request(body: dict, reply: dict, problem: str, model: str) -> dict:
    """The same conversation, plus the bad reply and what was wrong with it."""
    content = reply["choices"][0].get("message", {}).get("content") or ""
    turns = [
        {"role": "assistant", "content": content},
        {"role": "user", "content": REPAIR.format(problem=problem)},
    ]
    return {**body, "model": model, "messages": [*body["messages"], *turns]}


def schema_failed() -> GatewayError:
    return GatewayError(
        422,
        "The model's reply did not match the JSON schema, even after one repair try.",
        "invalid_output_error",
        "schema_validation_failed",
    )


def as_chunks(reply: dict) -> list[dict]:
    """A checked reply as stream chunks, for callers that asked for a stream."""
    base = {k: reply.get(k) for k in ("id", "created", "model")}
    base["object"] = "chat.completion.chunk"
    chunks = []
    for choice in reply["choices"]:
        delta = dict(choice.get("message") or {})
        if delta.get("tool_calls"):
            delta["tool_calls"] = [{"index": i, **c} for i, c in enumerate(delta["tool_calls"])]
        index = choice.get("index", 0)
        for part, reason in ((delta, None), ({}, choice.get("finish_reason"))):
            chunks.append(
                {**base, "choices": [{"index": index, "delta": part, "finish_reason": reason}]}
            )
    return [*chunks, {**base, "choices": [], "usage": reply.get("usage")}]
