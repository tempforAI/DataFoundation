"""Explicit bounded P112 read-only API draft trial, no document or model parsing."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from datafoundation.config import Secret
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.http.reader import Reader
from datafoundation.connect.http.shape import project
from datafoundation.connect.http.spec import SpecFailure, validate_spec
from datafoundation.connect.http.transport import HttpFailure

from .connect_api_safety import suspected_identifier as _suspected
from .errors import AiError


@dataclass(frozen=True)
class TrialResult:
    endpoint: str
    ok: bool
    sample_fields: tuple[dict[str, str], ...] = ()
    code: str = ""


async def trial_reads(
    spec: dict[str, Any],
    selections: dict[str, dict[str, Any]],
    slots: dict[str, Secret],
    policy: EgressPolicy,
) -> tuple[TrialResult, ...]:
    validate_spec(spec)
    expected = set() if spec["auth"]["type"] == "none" else {spec["auth"]["secret"]}
    if (
        set(slots) != expected
        or any(not isinstance(v, Secret) for v in slots.values())
        or not 1 <= len(selections) <= 5
    ):
        raise AiError("ai_input_unparsable")
    isolated = copy.deepcopy(spec)
    chosen = []
    for key, params in selections.items():
        selected = next((ep for ep in isolated.get("read_endpoints", []) if ep["key"] == key), None)
        if selected is None or (selected["method"] != "GET" and not selected.get("safe")):
            raise AiError("ai_input_unparsable")
        paging = selected.get("pagination", {})
        if paging.get("type") == "page":
            paging["size"] = 10
        if paging.get("type") == "offset":
            paging["limit"] = 10
        paginated = paging.get("type", "none") != "none"
        selected["max_pages"] = 2 if paginated else 1
        selected["realtime"] = {
            "enabled": True,
            "max_rows": 20 if paginated else 10,
            "max_pages": 2 if paginated else 1,
            "timeout_ms": 10000,
        }
        chosen.append((key, params, selected, paginated))
    isolated["retry"] = {"max_attempts": 1}
    isolated["follow_redirects"] = {"max_hops": 0, "allowed_hosts": []}
    # One reader and token bucket for all trial endpoints in this request.
    reader = Reader(isolated, slots, policy, concurrency=1)
    out = []
    for key, params, selected, paginated in chosen:
        try:
            result = await reader.read(key, params, max_rows=20 if paginated else 10)
            raw = result.records
            inferred = project(raw)
            explicit = project(raw, selected.get("fields")) if selected.get("fields") else None
            if explicit is not None and (
                explicit.cast_failures
                or not any(any(v is not None for v in row.values()) for row in explicit.rows)
            ):
                out.append(TrialResult(key, False, code="protocol_error"))
                continue
            if paginated and result.pages > 1 and len(raw) >= 20 and raw[:10] == raw[10:20]:
                out.append(TrialResult(key, False, code="pagination_loop"))
                continue
            out.append(
                TrialResult(
                    key,
                    True,
                    tuple(
                        {"name": col.name, "type": col.kind}
                        for col in inferred.columns
                        if not _suspected(col.label) and not _suspected(col.name)
                    ),
                )
            )
        except (HttpFailure, SpecFailure) as exc:
            out.append(
                TrialResult(
                    key, False, code=exc.category if isinstance(exc, HttpFailure) else exc.code
                )
            )
    return tuple(out)


async def trial_read(
    spec: dict[str, Any],
    endpoint: str,
    slots: dict[str, Secret],
    policy: EgressPolicy,
    params: dict[str, Any],
) -> TrialResult:
    return (await trial_reads(spec, {endpoint: params}, slots, policy))[0]
