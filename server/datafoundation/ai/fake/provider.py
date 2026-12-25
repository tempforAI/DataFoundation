"""Deterministic phase-one fake model, never a network or actual model call."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from datafoundation.ai.catalog_rules import Column, catalog_candidate
from datafoundation.ai.connect_api import fake_candidate_metadata
from datafoundation.ai.context import Prompt
from datafoundation.ai.gateway import ProviderReply
from datafoundation.ai.master_candidates import master_candidates


def _catalog(value: dict[str, Any]) -> dict[str, Any]:
    columns = []
    for item in value.get("columns", [])[:100]:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        columns.append(
            Column(
                item["name"],
                str(item.get("physical_type", "VARCHAR")),
                str(item.get("comment", "")),
                str(item.get("sensitivity", "internal")),
            )
        )
    return catalog_candidate(str(value.get("dataset", "")), tuple(columns))


class FakeProvider:
    name = "fake"
    model = "fake-rules-v1"

    async def complete(
        self, prompt: Prompt, schema: Mapping[str, Any], repair: tuple[str, ...] = ()
    ) -> ProviderReply:
        inputs = next((v for v in prompt.structured if isinstance(v, dict)), {})
        if prompt.task == "catalog.describe_table":
            output = _catalog(inputs)
        elif prompt.task == "connect.api_spec":
            output = fake_candidate_metadata(str(inputs.get("document", "")))
        elif prompt.task == "connect.master_data":
            output = master_candidates(inputs)
        else:
            return ProviderReply("", outcome="error")
        raw = json.dumps(output, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return ProviderReply(
            raw, prompt.estimated_input + (sum(map(len, repair)) + 1) // 2, (len(raw) + 1) // 2
        )
