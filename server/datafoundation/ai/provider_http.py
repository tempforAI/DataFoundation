"""Contract adapters for non-streaming emit-only providers via pinned egress.

The actual HTTP callable is injectable for synthetic fixture tests; no
provider is selected or invoked at application startup by this module.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from datafoundation.ai.context import Prompt
from datafoundation.ai.errors import AiError
from datafoundation.ai.gateway import ProviderReply
from datafoundation.config import Secret
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.http.transport import (
    HttpFailure,
    JsonResponse,
    Limits,
    checked_url,
    request_json,
)

Wire = Callable[..., Awaitable[JsonResponse]]


def _usage(raw: object, a: str, b: str, extras: tuple[str, ...] = ()) -> tuple[int, int, bool]:
    if not isinstance(raw, dict):
        return 0, 0, False
    fields = [raw.get(a), raw.get(b), *(raw.get(k, 0) for k in extras)]
    if any(type(v) is not int or not 0 <= v <= 2_000_000 for v in fields):
        return 0, 0, False
    ints = [int(v) for v in fields if isinstance(v, int)]
    return ints[0] + sum(ints[2:]), ints[1], True


def _shape_openai(raw: dict[str, Any]) -> ProviderReply:
    inp, out, known = _usage(raw.get("usage"), "prompt_tokens", "completion_tokens")
    choices = raw.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return ProviderReply("", inp, out, "invalid_output", usage_known=known)
    reason = choices[0].get("finish_reason")
    if reason == "length":
        return ProviderReply("", inp, out, "truncated", usage_known=known)
    if reason == "content_filter":
        return ProviderReply("", inp, out, "refused", usage_known=known)
    msg = choices[0].get("message")
    if not isinstance(msg, dict):
        return ProviderReply("", inp, out, "invalid_output", usage_known=known)
    if msg.get("refusal"):
        return ProviderReply("", inp, out, "refused", usage_known=known)
    calls = msg.get("tool_calls")
    if calls:
        if (
            not isinstance(calls, list)
            or len(calls) != 1
            or not isinstance(calls[0], dict)
            or calls[0].get("type") != "function"
        ):
            return ProviderReply("", inp, out, "invalid_output", usage_known=known)
        function = calls[0].get("function")
        if (
            not isinstance(function, dict)
            or function.get("name") != "emit"
            or not isinstance(function.get("arguments"), str)
        ):
            return ProviderReply("", inp, out, "invalid_output", usage_known=known)
        text = function["arguments"]
    else:
        text = msg.get("content")
    return ProviderReply(
        text if isinstance(text, str) else "",
        inp,
        out,
        "ok" if isinstance(text, str) else "invalid_output",
        usage_known=known,
    )


def _shape_anthropic(raw: dict[str, Any]) -> ProviderReply:
    inp, out, known = _usage(
        raw.get("usage"),
        "input_tokens",
        "output_tokens",
        ("cache_creation_input_tokens", "cache_read_input_tokens"),
    )
    stop = raw.get("stop_reason")
    if stop in ("max_tokens", "model_context_window_exceeded"):
        return ProviderReply("", inp, out, "truncated", usage_known=known)
    if stop == "refusal":
        return ProviderReply("", inp, out, "refused", usage_known=known)
    content = raw.get("content")
    if not isinstance(content, list) or not all(isinstance(x, dict) for x in content):
        return ProviderReply("", inp, out, "invalid_output", usage_known=known)
    calls = [x for x in content if x.get("type") == "tool_use"]
    if calls:
        if (
            len(calls) != 1
            or calls[0].get("name") != "emit"
            or not isinstance(calls[0].get("input"), dict)
        ):
            return ProviderReply("", inp, out, "invalid_output", usage_known=known)
        try:
            text = json.dumps(calls[0]["input"], ensure_ascii=False, allow_nan=False)
        except (ValueError, TypeError, RecursionError):
            return ProviderReply("", inp, out, "invalid_output", usage_known=known)
    else:
        text = "".join(
            x["text"] for x in content if x.get("type") == "text" and isinstance(x.get("text"), str)
        )
    return ProviderReply(text, inp, out, "ok" if text else "invalid_output", usage_known=known)


class HttpProvider:
    def __init__(
        self,
        name: str,
        model: str,
        base_url: str,
        key: Secret,
        policy: EgressPolicy,
        *,
        wire: Wire = request_json,
        timeout: float = 60,
    ) -> None:
        if (
            name not in {"openai_compatible", "anthropic"}
            or not model
            or not isinstance(key, Secret)
        ):
            raise AiError("ai_unavailable")
        try:
            url = checked_url(base_url)
            if (
                url.query
                or urlsplit(base_url).fragment
                or key.reveal() in model
                or key.reveal() in base_url
            ):
                raise ValueError
        except (HttpFailure, ValueError):
            raise AiError("ai_unavailable") from None
        if not 0 < timeout <= 120:
            raise AiError("ai_unavailable")
        self.name, self.model = name, model
        self._endpoint = base_url.rstrip("/") + (
            "/chat/completions" if name == "openai_compatible" else "/v1/messages"
        )
        self._key, self._policy, self._wire, self._timeout = key, policy, wire, timeout

    async def complete(
        self, prompt: Prompt, schema: Mapping[str, Any], repair: tuple[str, ...] = ()
    ) -> ProviderReply:
        messages = [{"role": "user", "content": text} for text in prompt.messages]
        if repair:
            messages.append(
                {"role": "user", "content": "请仅修复结构错误：" + "；".join(repair[:5])}
            )
        if self.name == "openai_compatible":
            body = {
                "model": self.model,
                "messages": [{"role": "system", "content": prompt.system}, *messages],
                "stream": False,
                "tools": [
                    {"type": "function", "function": {"name": "emit", "parameters": dict(schema)}}
                ],
                "tool_choice": {"type": "function", "function": {"name": "emit"}},
            }
            headers = {"Authorization": "Bearer " + self._key.reveal()}
        else:
            body = {
                "model": self.model,
                "system": [
                    {"type": "text", "text": prompt.system, "cache_control": {"type": "ephemeral"}}
                ],
                "messages": messages,
                "max_tokens": prompt.max_output,
                "tools": [{"name": "emit", "input_schema": dict(schema)}],
                "tool_choice": {"type": "tool", "name": "emit"},
            }
            headers = {"x-api-key": self._key.reveal(), "anthropic-version": "2023-06-01"}
        try:
            response = await self._wire(
                self._policy,
                "POST",
                self._endpoint,
                headers=headers,
                body=body,
                limits=Limits(
                    max_bytes=1_048_576,
                    total_seconds=self._timeout,
                    read_seconds=self._timeout,
                    redirects=0,
                ),
            )
        except HttpFailure as exc:
            return ProviderReply(
                "",
                outcome="error",
                retryable=exc.category in {"timeout", "connect_failed"},
                usage_known=False,
            )
        if response.status == 429 or 500 <= response.status <= 599:
            delay = None
            try:
                delay = float(response.retry_after) if response.retry_after is not None else None
            except ValueError:
                pass
            return ProviderReply(
                "", outcome="error", retryable=True, retry_after=delay, usage_known=False
            )
        if response.status != 200 or not isinstance(response.data, dict):
            return ProviderReply("", outcome="error", usage_known=False)
        return (
            _shape_openai(response.data)
            if self.name == "openai_compatible"
            else _shape_anthropic(response.data)
        )
