from __future__ import annotations

from dataclasses import replace
from typing import Any, cast
from uuid import uuid4

import pytest

from datafoundation.ai.context import Prompt, assemble
from datafoundation.ai.errors import AiError
from datafoundation.ai.gateway import Caller, Gateway, ProviderReply
from datafoundation.store import Database
from tests.support.clock import FrozenClock


class Provider:
    name = "fake"
    model = "fixture"

    async def complete(self, *args: Any, **kwargs: Any) -> ProviderReply:
        raise AssertionError("test harness overrides only admission attempt")


class Harness(Gateway):
    def __init__(
        self,
        replies: list[tuple[ProviderReply, tuple[str, ...], object]],
        *,
        clock: FrozenClock | None = None,
        enabled: bool = True,
        retries: int = 2,
    ) -> None:
        self.items = replies
        self.repairs: list[tuple[str, ...]] = []
        self.sleeps: list[float] = []
        super().__init__(
            cast(Database, object()),
            Provider(),
            clock=clock or FrozenClock(),
            enabled=enabled,
            retries=retries,
            sleep=self._sleep,
        )

    async def _sleep(self, delay: float) -> None:
        self.sleeps.append(delay)

    async def _attempt(
        self, caller: Caller, prompt: Prompt, schema: Any, repair: tuple[str, ...], remaining: float
    ) -> tuple[ProviderReply, tuple[str, ...], object]:
        self.repairs.append(repair)
        return self.items.pop(0)


SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}
CALLER = Caller(uuid4(), uuid4(), uuid4())
PROMPT = assemble("connect.api_spec", ())


@pytest.mark.asyncio
async def test_gateway_one_repair_retries_and_circuit() -> None:
    failure = ProviderReply("{}", 1, 2, "invalid_output")
    success = ProviderReply("{}", 3, 4, "ok")
    h = Harness([(failure, ("$: required",), None), (success, (), {})])
    result = await h.complete(CALLER, PROMPT, SCHEMA)
    assert result.input_tokens == 4 and result.output_tokens == 6
    assert len(h.repairs) == 2 and "$: required" in h.repairs[1]
    h = Harness([(failure, (), None), (failure, (), None)])
    with pytest.raises(AiError, match="ai_output_invalid"):
        await h.complete(CALLER, PROMPT, SCHEMA)
    h = Harness(
        [
            (ProviderReply("", outcome="error", retryable=True, retry_after=2), (), None),
            (success, (), {}),
        ]
    )
    assert (await h.complete(CALLER, PROMPT, SCHEMA)).output == {}
    assert h.sleeps == [2]
    for status, code in [("truncated", "llm_output_truncated"), ("refused", "llm_refused")]:
        h = Harness([(ProviderReply("", outcome=status), (), None)])
        with pytest.raises(AiError, match=code):
            await h.complete(CALLER, PROMPT, SCHEMA)
        assert h.sleeps == []
    clock = FrozenClock()
    h = Harness(
        [(ProviderReply("", outcome="error"), (), None)] * 5 + [(success, (), {})], clock=clock
    )
    for _ in range(6):
        with pytest.raises(AiError, match="llm_error"):
            await h.complete(CALLER, PROMPT, SCHEMA)
    assert len(h.repairs) == 5
    clock.advance(60)
    assert (await h.complete(CALLER, PROMPT, SCHEMA)).output == {}


@pytest.mark.asyncio
async def test_disabled_and_invalid_task_prompt_never_dispatch() -> None:
    h = Harness([], enabled=False)
    with pytest.raises(AiError, match="ai_disabled"):
        await h.complete(CALLER, PROMPT, SCHEMA)
    h = Harness([])
    with pytest.raises(AiError, match="ai_context_too_large"):
        await h.complete(CALLER, replace(PROMPT, system="untrusted"), SCHEMA)
    with pytest.raises(AiError, match="ai_output_invalid"):
        await h.complete(CALLER, PROMPT, {"$ref": "attacker"})
    assert not h.repairs


@pytest.mark.asyncio
async def test_non_llm_error_breaks_consecutive_circuit() -> None:
    error: tuple[ProviderReply, tuple[str, ...], object] = (
        ProviderReply("", outcome="error"),
        (),
        None,
    )
    refused: tuple[ProviderReply, tuple[str, ...], object] = (
        ProviderReply("", outcome="refused"),
        (),
        None,
    )
    h = Harness([error] * 4 + [refused] + [error] * 4)
    for _ in range(4):
        with pytest.raises(AiError, match="llm_error"):
            await h.complete(CALLER, PROMPT, SCHEMA)
    with pytest.raises(AiError, match="llm_refused"):
        await h.complete(CALLER, PROMPT, SCHEMA)
    for _ in range(4):
        with pytest.raises(AiError, match="llm_error"):
            await h.complete(CALLER, PROMPT, SCHEMA)
    assert h.open_until is None and len(h.repairs) == 9
