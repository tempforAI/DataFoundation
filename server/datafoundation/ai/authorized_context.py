"""Production-bound metadata loaders: no raw rows, source configs or keys."""

from __future__ import annotations

from datafoundation.ai.context import DataBlock, Prompt, assemble
from datafoundation.ai.errors import AiError
from datafoundation.ai.gateway import Caller, _access
from datafoundation.clock import SYSTEM_CLOCK, Clock
from datafoundation.store import Database


async def catalog_prompt(db: Database, caller: Caller, *, clock: Clock = SYSTEM_CLOCK) -> Prompt:
    if caller.resource is None:
        raise AiError("permission_denied")
    # Same authority as Gateway.complete; metadata is loaded under the same
    # tenant context and owner/current permission checks before prompt assembly.
    authority = assemble("catalog.describe_table", ())
    async with db.in_tenant(caller.tenant) as tx:
        await _access(tx, caller, authority, clock)
        dataset = await tx.fetchrow(
            """SELECT id,space,name,label,description FROM df.datasets WHERE id=$1""",
            caller.resource,
        )
        if dataset is None:
            raise AiError("permission_denied")
        columns = await tx.fetch(
            """SELECT id,name,engine_type,description,sensitivity FROM df.dataset_columns
               WHERE dataset_id=$1 AND removed_at IS NULL AND NOT is_system
               ORDER BY ordinal LIMIT 101""",
            caller.resource,
        )
        if len(columns) > 100:
            raise AiError("ai_context_too_large")
        # Admin metadata: secret column names/type allowed, no values or physical
        # file paths, raw source config, connection details or samples.
        info = {
            "dataset": f"{dataset['space']}.{dataset['name']}",
            "label": dataset["label"],
            "description": dataset["description"],
            "columns": [
                {
                    "name": row["name"],
                    "physical_type": row["engine_type"],
                    "comment": row["description"],
                    "sensitivity": row["sensitivity"],
                }
                for row in columns
            ],
        }
        return assemble(
            "catalog.describe_table",
            (DataBlock("dataset", str(dataset["id"]), info, required=True),),
        )


async def api_document_prompt(
    db: Database,
    caller: Caller,
    document: str,
    *,
    hint: str = "",
    clock: Clock = SYSTEM_CLOCK,
) -> Prompt:
    if not isinstance(document, str) or not 1 <= len(document) <= 60_000 or len(hint) > 200:
        raise AiError("ai_context_too_large")
    authority = assemble("connect.api_spec", ())
    async with db.in_tenant(caller.tenant) as tx:
        await _access(tx, caller, authority, clock)
    # User-supplied base URL is intentionally not an input to the model.
    return assemble(
        "connect.api_spec",
        (DataBlock("document", "user-doc", {"document": document}, required=True),),
        request=hint,
    )


async def master_prompt(db: Database, caller: Caller, *, clock: Clock = SYSTEM_CLOCK) -> Prompt:
    """Only registered source metadata and fresh published ontology metadata."""
    import json
    from typing import Any

    from datafoundation.ai.master_candidates import rank_master

    if caller.resource is None:
        raise AiError("permission_denied")
    authority = assemble("connect.master_data", ())
    async with db.in_tenant(caller.tenant) as tx:
        await _access(tx, caller, authority, clock)
        rows = await tx.fetch(
            """SELECT id,space,name,label,description,primary_key,row_estimate
               FROM df.datasets WHERE source_id=$1 AND kind='federated'
               ORDER BY id LIMIT 101""",
            caller.resource,
        )
        if len(rows) > 100:
            raise AiError("ai_context_too_large")
        tables = []
        for row in rows:
            columns = await tx.fetch(
                """SELECT name,engine_type,logical_type,label,description,sensitivity
                   FROM df.dataset_columns WHERE dataset_id=$1 AND removed_at IS NULL
                   AND NOT is_system ORDER BY ordinal LIMIT 101""",
                row["id"],
            )
            if len(columns) > 100:
                raise AiError("ai_context_too_large")
            pk = list(row["primary_key"])
            tables.append(
                {
                    "dataset": f"{row['space']}.{row['name']}",
                    "name": row["name"],
                    "label": row["label"],
                    "comment": row["description"],
                    "primary_key": pk,
                    "row_estimate": row["row_estimate"],
                    "columns": [
                        {
                            "name": c["name"],
                            "physical_type": c["engine_type"],
                            "logical_type": c["logical_type"],
                            "label": c["label"],
                            "comment": c["description"],
                            "sensitivity": c["sensitivity"],
                            "unique": len(pk) == 1 and c["name"] == pk[0],
                        }
                        for c in columns
                    ],
                }
            )
        cached = await tx.fetchval(
            """SELECT doc FROM df.zens_ontology_cache WHERE ontology_seq>0
               AND checked_at>clock_timestamp()-interval '10 minutes'"""
        )
        try:
            doc = json.loads(cached) if isinstance(cached, str) else cached
        except ValueError:
            raise AiError("ai_unavailable") from None
        if (
            not isinstance(doc, dict)
            or type(doc.get("format")) is not int
            or doc["format"] != 1
            or not isinstance(doc.get("object_types"), list)
        ):
            raise AiError("ai_unavailable")
        objects: list[dict[str, Any]] = []
        for obj in doc["object_types"][:100]:
            if not isinstance(obj, dict) or obj.get("status") == "archived":
                continue
            sem = obj.get("semantics")
            if not isinstance(sem, dict) or sem.get("identity_suspended") is True:
                continue
            identity = sem.get("identity")
            props = obj.get("properties")
            if (
                not isinstance(obj.get("key"), str)
                or not isinstance(identity, list)
                or not 1 <= len(identity) <= 3
                or not all(isinstance(k, str) for k in identity)
                or not isinstance(props, list)
            ):
                continue
            properties = []
            for p in props[:100]:
                if (
                    isinstance(p, dict)
                    and isinstance(p.get("key"), str)
                    and isinstance(p.get("type"), str)
                ):
                    properties.append(
                        {
                            "key": p["key"],
                            "type": p["type"],
                            "label": str(p.get("label", "")),
                            "synonyms": [s for s in p.get("synonyms", []) if isinstance(s, str)]
                            if isinstance(p.get("synonyms"), list)
                            else [],
                            "required": p.get("required") is True,
                        }
                    )
            if not set(identity) <= {p["key"] for p in properties}:
                continue
            objects.append(
                {
                    "key": obj["key"],
                    "label": str(obj.get("label", "")),
                    "identity": identity,
                    "properties": properties,
                }
            )
        if not objects:
            raise AiError("ai_unavailable")
        ranked = sorted(tables, key=lambda table: (-rank_master(table)[0], table["dataset"]))[:10]
        return assemble(
            "connect.master_data",
            (
                DataBlock(
                    "master",
                    str(caller.resource),
                    {"datasets": ranked, "objects": objects},
                    required=True,
                ),
            ),
        )
