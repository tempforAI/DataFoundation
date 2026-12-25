"""Bounded per-batch upstream protocol with explicit retry and durable commit boundary."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from uuid import UUID

from datafoundation.connect.master_sync.mapping import MappingError, ValidatedMapping
from datafoundation.connect.master_sync.planner import PreparedRow, RunPlan, batches

_RETRY = (1.0, 5.0, 30.0)


class UpstreamError(Exception):
    def __init__(self, status: int | None, code: str, retry_after: float | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True)
class ItemOutcome:
    index: int
    status: str
    record_id: UUID | None
    version: int | None
    error_code: str | None = None


Sender = Callable[[str, str, tuple[PreparedRow, ...]], Awaitable[Mapping[str, object]]]
Commit = Callable[[tuple[PreparedRow, ...], tuple[ItemOutcome, ...], bytes], Awaitable[None]]
Sleeper = Callable[[float], Awaitable[None]]


def parse_outcomes(raw: Mapping[str, object], count: int) -> tuple[ItemOutcome, ...]:
    results = raw.get("results")
    summary = raw.get("summary")
    if not isinstance(results, list) or len(results) != count or not isinstance(summary, dict):
        raise UpstreamError(None, "invalid_upstream_response")
    parsed: dict[int, ItemOutcome] = {}
    counters = {"created": 0, "updated": 0, "unchanged": 0, "failed": 0}
    for item in results:
        if not isinstance(item, dict):
            raise UpstreamError(None, "invalid_upstream_response")
        index, status = item.get("index"), item.get("status")
        if (
            type(index) is not int
            or not 0 <= index < count
            or index in parsed
            or not isinstance(status, str)
            or status not in counters
        ):
            raise UpstreamError(None, "invalid_upstream_response")
        counters[status] += 1
        if status == "failed":
            error = item.get("error")
            if not isinstance(error, dict) or not isinstance(error.get("code"), str):
                raise UpstreamError(None, "invalid_upstream_response")
            code = error["code"]
            if (
                not code
                or len(code) > 64
                or not all(c.isascii() and (c.isalnum() or c == "_") for c in code)
            ):
                raise UpstreamError(None, "invalid_upstream_response")
            parsed[index] = ItemOutcome(index, status, None, None, code)
        else:
            try:
                record_id = UUID(item.get("id"))
                if str(record_id) != item["id"] or type(item.get("version")) is not int:
                    raise ValueError
                if item["version"] < 1:
                    raise ValueError
            except (ValueError, TypeError, AttributeError) as exc:
                raise UpstreamError(None, "invalid_upstream_response") from exc
            parsed[index] = ItemOutcome(index, status, record_id, item["version"])
    if any(type(summary.get(k)) is not int or summary[k] != v for k, v in counters.items()):
        raise UpstreamError(None, "invalid_upstream_response")
    return tuple(parsed[i] for i in range(count))


def _retryable(exc: UpstreamError) -> bool:
    return (
        exc.status == 429
        or exc.status is not None
        and 500 <= exc.status <= 599
        or (exc.status is None and exc.code in {"transport_failure", "zens_unavailable", "timeout"})
    )


async def _send_batch(
    mapping: ValidatedMapping,
    batch: tuple[PreparedRow, ...],
    send: Sender,
    sleep: Sleeper,
    *,
    strict_binding: bool = False,
) -> tuple[ItemOutcome, ...]:
    uncertain = False
    for attempt in range(len(_RETRY) + 1):
        try:
            async with asyncio.timeout(30):
                response = await send(mapping.spec.object_type, mapping.match, batch)
            result = parse_outcomes(response, len(batch))
            return result
        except TimeoutError:
            exc = UpstreamError(None, "timeout")
        except UpstreamError as error:
            exc = error
        except MappingError:
            # Prior ambiguous dispatch cannot become a claim of no effect
            # merely because the current owner/binding is no longer allowed.
            if strict_binding and uncertain:
                raise UpstreamError(None, "master_write_outcome_unknown") from None
            raise
        retryable = _retryable(exc)
        if strict_binding and (
            (retryable and exc.status != 429) or exc.code == "invalid_upstream_response"
        ):
            uncertain = True
        if not retryable or attempt == len(_RETRY):
            # A retry within this live target is bound to the same epoch,
            # installation and source identity. Once that proof is lost (or
            # exhausted), the next fresh job must not silently retry.
            if strict_binding and uncertain:
                raise UpstreamError(None, "master_write_outcome_unknown") from None
            raise exc
        if exc.retry_after is not None and (
            not math.isfinite(exc.retry_after) or not 0 <= exc.retry_after <= 86400
        ):
            raise UpstreamError(
                None,
                "master_write_outcome_unknown"
                if strict_binding and uncertain
                else "zens_unavailable",
            )
        delay = max(_RETRY[attempt], exc.retry_after or 0.0)
        if not 0 <= delay <= 86400:
            raise UpstreamError(
                None,
                "master_write_outcome_unknown"
                if strict_binding and uncertain
                else "zens_unavailable",
            )
        await sleep(delay)
    raise AssertionError("retry loop exhausted")


async def execute_plan(
    mapping: ValidatedMapping,
    plan: RunPlan,
    send: Sender,
    commit: Commit,
    *,
    checkpoint: bytes | None = None,
    stored_fingerprint: bytes | None = None,
    sleep: Sleeper = asyncio.sleep,
    strict_binding: bool = False,
) -> None:
    """Caller persists fingerprint before first send and commits each batch atomically.

    A crash after remote success but before this callback leaves checkpoint
    unchanged; replaying the same batch is idempotent under 03 §8.2.
    """
    if (
        checkpoint is not None
        and stored_fingerprint is None
        or stored_fingerprint is not None
        and stored_fingerprint != plan.fingerprint
    ):
        raise MappingError("source_snapshot_changed")
    if not mapping.spec.enabled:
        raise MappingError("mapping_disabled")
    if mapping.spec.delete_policy.mode != "none":
        raise MappingError("delete_mark_requires_existing_only_upsert")
    for batch in batches(plan, mapping.match, mapping.spec.batch_size, checkpoint=checkpoint):
        outcomes = await _send_batch(mapping, batch, send, sleep, strict_binding=strict_binding)
        await commit(batch, outcomes, batch[-1].identity_digest)
        if any(
            x.error_code in {"permission_denied", "field_forbidden", "out_of_scope"}
            for x in outcomes
        ):
            raise UpstreamError(403, "permission_denied")
