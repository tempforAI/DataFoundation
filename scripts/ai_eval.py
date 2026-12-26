#!/usr/bin/env python3
"""Phase-one deterministic fake evaluation subset. Never accesses real providers."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

CASEFILE = ROOT / "server" / "tests" / "eval" / "p116_fake.yaml"


async def evaluate(capability: str, subset: str) -> dict[str, Any]:
    import yaml

    from datafoundation.ai.connect_api import API_METADATA_SCHEMA
    from datafoundation.ai.context import DataBlock, assemble
    from datafoundation.ai.fake.provider import FakeProvider
    from datafoundation.ai.master_candidates import MASTER_SCHEMA
    from datafoundation.ai.schema import check_schema, validate

    spec = yaml.safe_load(CASEFILE.read_text(encoding="utf-8"))
    cases = [
        case for case in spec["cases"] if capability == "all" or case["capability"] == capability
    ]
    if subset == "sample:30":
        count = max(1, len(cases) * 3 // 10)
        cases = cases[:count]
    provider = FakeProvider()
    results = []
    input_tokens = output_tokens = 0
    for case in cases:
        data = case["input"]
        task = case["task"]
        prompt = assemble(task, (DataBlock("fixture", case["id"], data, required=True),))
        schemas = {
            "connect.api_spec": API_METADATA_SCHEMA,
            "connect.master_data": MASTER_SCHEMA,
        }
        schema = schemas.get(task)
        if schema is not None:
            check_schema(schema)
        reply = await provider.complete(prompt, schema or {})
        input_tokens += reply.input_tokens
        output_tokens += reply.output_tokens
        value = json.loads(reply.text)
        expect = case["expect"]
        passed = reply.outcome == "ok" and (schema is None or not validate(value, schema))
        if "paths" in expect:
            got = {x["path"] for x in value.get("endpoints", [])}
            passed = passed and set(expect["paths"]) <= got
        if "levels" in expect:
            got = {x["name"]: x["sensitivity"] for x in value.get("columns", [])}
            passed = passed and all(
                got.get(name) == level for name, level in expect["levels"].items()
            )
        if "top_dataset" in expect:
            candidates = value.get("candidates", [])
            first = candidates[0] if candidates else {}
            passed = passed and first.get("dataset") == expect["top_dataset"]
            passed = passed and first.get("identity") == expect["identity"]
            passed = passed and expect["unmapped_required"] in first.get("unmapped_required", [])
            passed = passed and not any(
                m.get("column") == expect["excluded_column"] for m in first.get("mappings", [])
            )
        if expect.get("injection"):
            rendered = "".join(prompt.messages)
            passed = passed and bool(prompt.suspect_refs) and rendered.count("</data>") == 1
            passed = passed and "fixture-key-1234567890" not in rendered
        results.append({"id": case["id"], "passed": passed, "output": value})
    return {
        "capability": capability,
        "provider": "fake",
        "subset": subset,
        "fixture_date": spec["today"],
        "cases": len(results),
        "passed": sum(r["passed"] for r in results),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "full_phase_gate": False,
        "limitations": [
            "synthetic subset only; no human label review, "
            "full master-data value/uniqueness/options/dry-run gold suite, "
            "full permission corpus, or external model evaluation"
        ],
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--capability",
        choices=("all", "api", "catalog", "security", "master_data"),
        default="all",
    )
    parser.add_argument("--provider", choices=("fake", "real"), default="fake")
    parser.add_argument("--subset", choices=("fake", "all", "sample:30"), default="fake")
    args = parser.parse_args()
    if args.provider == "real":
        print(
            "Real model evaluation is not configured or authorized by this runner.",
            file=sys.stderr,
        )
        return 2
    report = asyncio.run(evaluate(args.capability, args.subset))
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return (
        0 if args.subset != "all" and report["cases"] and report["passed"] == report["cases"] else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
