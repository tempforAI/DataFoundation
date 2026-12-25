"""Conservative dependency inventory for metadata-only federated retirement.

All reads are tenant-scoped and performed after the tenant mutation lock.
Unknown executable references block rather than guessing that a delete is safe.
Historical audit/access records are never deleted or reinterpreted.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import UUID

from sqlglot import exp

from datafoundation.gateway.rewrite import _resolve_tables
from datafoundation.gateway.syntax import GatewayError, _check_allowed, _parse_single
from datafoundation.policy.decision import decide, decide_resource
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Row, Tx


@dataclass(frozen=True)
class Dependency:
    kind: str
    id: str | None
    name: str | None


# Known metadata FKs. A future, unexpected FK (even a CASCADE/SET NULL one)
# is reason to deny until its tenant-safe dependency semantics are implemented.
_EXPECTED_FKS = {
    ("df", "dataset_columns", ("tenant_id", "dataset_id"), "c", True),
    ("df", "syncs", ("tenant_id", "source_dataset_id"), "a", True),
    ("df", "syncs", ("tenant_id", "target_dataset_id"), "n", True),
    ("df", "sync_initial_attempts", ("tenant_id", "source_dataset_id"), "a", True),
    ("df", "models", ("tenant_id", "output_dataset_id"), "a", True),
    ("df", "mirror_objects", ("tenant_id", "dataset_id"), "n", True),
    ("df", "quality_rules", ("tenant_id", "dataset_id"), "c", True),
    ("df", "ai_suggestions", ("tenant_id", "dataset_id"), "c", True),
    ("df", "master_syncs", ("tenant_id", "source_dataset_id"), "a", True),
}

_MAX_REFS = 1000
_UNKNOWN = Dependency("dependency", None, None)


async def _known_fk_schema(tx: Tx) -> bool:
    rows = await tx.fetch(
        """SELECT n.nspname,c.relname,f.confdeltype::text AS mode,
            f.confrelid=to_regclass('df.datasets') AS targets_dataset,
            ARRAY(SELECT a.attname::text FROM unnest(f.conkey) WITH ORDINALITY k(attnum,ord)
                JOIN pg_attribute a ON a.attrelid=f.conrelid AND a.attnum=k.attnum
                ORDER BY k.ord) AS cols
        FROM pg_constraint f JOIN pg_class c ON c.oid=f.conrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE f.contype='f' AND f.confrelid IN (
            to_regclass('df.datasets'),to_regclass('df.dataset_columns'))"""
    )
    return {
        (r["nspname"], r["relname"], tuple(r["cols"]), r["mode"], r["targets_dataset"])
        for r in rows
    } == _EXPECTED_FKS


def logical_reference(sql: object, full_name: str) -> bool | None:
    """Resolve actual base-table references; None is ambiguous and blocks."""
    if not isinstance(sql, str):
        return None
    try:
        root = _parse_single(sql)
        _check_allowed(root)
        for table, cte in _resolve_tables(root):
            if cte is not None or isinstance(table.this, exp.GenerateSeries):
                continue
            if not table.db or table.catalog:
                return None
            if f"{table.db.lower()}.{table.name.lower()}" == full_name:
                return True
        return False
    except (GatewayError, RecursionError, ValueError, TypeError):
        return None


# Direct FK, lineage, current work/result and native action references.
_DIRECT = """SELECT kind,id,name FROM (
 SELECT 'sync' AS kind,id::text,name FROM df.syncs
   WHERE tenant_id=$1 AND (source_dataset_id=$2 OR target_dataset_id=$2)
 UNION ALL SELECT 'dependency',NULL,NULL FROM df.sync_initial_attempts
   WHERE tenant_id=$1 AND (source_dataset_id=$2 OR target_dataset_id=$2)
 UNION ALL SELECT 'model',id::text,name FROM df.models
   WHERE tenant_id=$1 AND output_dataset_id=$2
 UNION ALL SELECT 'mirror',id::text,object_key FROM df.mirror_objects
   WHERE tenant_id=$1 AND dataset_id=$2
 UNION ALL SELECT 'master_sync',id::text,name FROM df.master_syncs
   WHERE tenant_id=$1 AND source_dataset_id=$2
 UNION ALL SELECT 'dependency',NULL,NULL FROM df.master_sync_state
   WHERE tenant_id=$1 AND identity_material_source_dataset_id=$2
 UNION ALL SELECT 'quality_rule',id::text,name FROM df.quality_rules
   WHERE tenant_id=$1 AND dataset_id=$2
 UNION ALL SELECT 'ai_suggestion',id::text,NULL FROM df.ai_suggestions
   WHERE tenant_id=$1 AND dataset_id=$2
 UNION ALL SELECT 'dependency',NULL,NULL FROM df.lineage_columns
   WHERE tenant_id=$1 AND (to_dataset_id=$2 OR from_dataset_id=$2)
 UNION ALL SELECT 'dependency',NULL,NULL FROM df.lineage_edges
   WHERE tenant_id=$1 AND (
        (from_type='dataset' AND from_id IN ($2::uuid::text,$5))
        OR (to_type='dataset' AND to_id IN ($2::uuid::text,$5)) OR via_id=$2::uuid::text)
   AND NOT (from_type='source' AND from_id=$3::uuid::text AND to_type='dataset'
        AND to_id=$2::uuid::text AND via_type='registration' AND via_id=$2::uuid::text)
 UNION ALL SELECT 'action',id::text,name FROM df.actions
   WHERE tenant_id=$1 AND source_id=$3
   AND ($4::text IS NULL OR target->>'kind' IS DISTINCT FROM 'sql'
        OR target->>'target_table' IS NULL OR target->>'target_table'=$4
        OR target->>'target_table' !~ '^[A-Za-z_][A-Za-z0-9_]{0,62}[.][A-Za-z_][A-Za-z0-9_]{0,62}$'
        OR CASE WHEN jsonb_typeof(target->'native_identity')='object' AND $6::jsonb IS NOT NULL
           THEN (target->'native_identity')-'config_version'=$6::jsonb ELSE false END)
 UNION ALL SELECT 'dataset',id::text,space||'.'||name FROM df.datasets
   WHERE tenant_id=$1 AND id<>$2 AND source_id=$3 AND kind='federated'
   AND ($4::text IS NULL OR origin='view_sql'
        OR physical->>'schema' IS NULL OR physical->>'table' IS NULL
        OR (physical->>'schema')||'.'||(physical->>'table')=$4
        OR CASE WHEN jsonb_typeof(physical->'native_identity')='object' AND $6::jsonb IS NOT NULL
           THEN (physical->'native_identity')-'config_version'=$6::jsonb ELSE false END)
 UNION ALL SELECT 'job',id::text,NULL FROM df.df_jobs
   WHERE tenant_id=$1 AND status IN ('pending','running') AND target_id=$2
 UNION ALL SELECT 'agent_result',id::text,NULL FROM df.agent_results
   WHERE tenant_id=$1 AND expires_at>clock_timestamp()
     AND source_datasets @> jsonb_build_array(jsonb_build_object('dataset_id',$2::uuid::text))
 UNION ALL SELECT 'export',e.id::text,NULL FROM df.exports e
   WHERE e.tenant_id=$1 AND e.kind='query' AND
     (e.status IN ('queued','running') OR
      (e.status='succeeded' AND e.file_deleted_at IS NULL AND e.file_path IS NOT NULL))
     AND EXISTS (SELECT 1 FROM df.access_log a
       WHERE a.tenant_id=e.tenant_id AND a.export_id=e.id
       AND a.datasets @> jsonb_build_array(jsonb_build_object('id',$2::uuid::text)))
) refs LIMIT 1001"""

# Stored executable SQL is parsed using the actual gateway's syntax/scope
# checks. A candidate whose reference cannot be determined blocks safely.
_SQL = """SELECT kind,id,name,sql FROM (
 SELECT 'model' AS kind,id::text,name,sql FROM df.models WHERE tenant_id=$1
 UNION ALL SELECT 'dataset',id::text,space||'.'||name,view_sql FROM df.datasets
   WHERE tenant_id=$1 AND id<>$2 AND origin='view_sql'
 UNION ALL SELECT 'verified_query',id::text,NULL,plan->>'sql' FROM df.verified_queries
   WHERE tenant_id=$1 AND route='sql'
 UNION ALL SELECT 'data_api',id::text,name,definition->>'sql' FROM df.data_apis
   WHERE tenant_id=$1 AND kind='fixed_query'
 UNION ALL SELECT 'data_api',id::text,name,
   coalesce(published_definition->>'sql',published_definition->'definition'->>'sql')
   FROM df.data_apis WHERE tenant_id=$1 AND kind='fixed_query' AND published_definition IS NOT NULL
 UNION ALL SELECT 'agent_result',id::text,NULL,logical_sql FROM df.agent_results
   WHERE tenant_id=$1 AND expires_at>clock_timestamp()
 UNION ALL SELECT 'export',id::text,NULL,spec->>'sql' FROM df.exports
   WHERE tenant_id=$1 AND kind='query' AND
   (status IN ('queued','running') OR
     (status='succeeded' AND file_deleted_at IS NULL AND file_path IS NOT NULL))
) refs LIMIT 1001"""

# JSON configuration or active work can hold IDs/column IDs or logical names
# without SQL-level FKs. Return only a generic blocker, never private payloads.
_JSON = """WITH docs AS MATERIALIZED (
 SELECT lower(value::text) AS body FROM (
  SELECT doc AS value FROM df.semantic_drafts WHERE tenant_id=$1
  UNION ALL SELECT doc FROM df.semantic_releases WHERE tenant_id=$1
  UNION ALL SELECT spec FROM df.dashboards WHERE tenant_id=$1
  UNION ALL SELECT definition FROM df.data_apis WHERE tenant_id=$1
  UNION ALL SELECT published_definition FROM df.data_apis WHERE tenant_id=$1
  UNION ALL SELECT params FROM df.data_apis WHERE tenant_id=$1
  UNION ALL SELECT columns FROM df.syncs WHERE tenant_id=$1
  UNION ALL SELECT cursor_spec FROM df.syncs WHERE tenant_id=$1
  UNION ALL SELECT delete_detection FROM df.syncs WHERE tenant_id=$1
  UNION ALL SELECT incremental FROM df.models WHERE tenant_id=$1
  UNION ALL SELECT trigger FROM df.models WHERE tenant_id=$1
  UNION ALL SELECT column_docs FROM df.models WHERE tenant_id=$1
  UNION ALL SELECT identity FROM df.master_syncs WHERE tenant_id=$1
  UNION ALL SELECT fields FROM df.master_syncs WHERE tenant_id=$1
  UNION ALL SELECT params FROM df.quality_rules WHERE tenant_id=$1
  UNION ALL SELECT depends_on FROM df.verified_queries WHERE tenant_id=$1
  UNION ALL SELECT plan FROM df.verified_queries WHERE tenant_id=$1
  UNION ALL SELECT input FROM df.ai_drafts WHERE tenant_id=$1
    AND status IN ('running','pending','partially_applied') AND expires_at>clock_timestamp()
  UNION ALL SELECT content FROM df.ai_drafts WHERE tenant_id=$1
    AND status IN ('running','pending','partially_applied') AND expires_at>clock_timestamp()
  UNION ALL SELECT checks FROM df.ai_drafts WHERE tenant_id=$1
    AND status IN ('running','pending','partially_applied') AND expires_at>clock_timestamp()
  UNION ALL SELECT content FROM df.draft_packages WHERE tenant_id=$1
    AND consumed_at IS NULL AND expires_at>clock_timestamp()
  UNION ALL SELECT checks FROM df.draft_packages WHERE tenant_id=$1
    AND consumed_at IS NULL AND expires_at>clock_timestamp()
  UNION ALL SELECT source_datasets FROM df.agent_results WHERE tenant_id=$1
    AND expires_at>clock_timestamp()
  UNION ALL SELECT spec FROM df.exports WHERE tenant_id=$1 AND kind='query'
    AND (status IN ('queued','running') OR
      (status='succeeded' AND file_deleted_at IS NULL AND file_path IS NOT NULL))
  UNION ALL SELECT payload FROM df.df_jobs WHERE tenant_id=$1 AND status IN ('pending','running')
  UNION ALL SELECT result FROM df.df_jobs WHERE tenant_id=$1 AND status IN ('pending','running')
  UNION ALL SELECT column_rules FROM df.grants WHERE tenant_id=$1
    AND NOT (resource_type='dataset' AND resource_ref=$2::uuid::text)
  UNION ALL SELECT row_filter FROM df.grants WHERE tenant_id=$1
    AND NOT (resource_type='dataset' AND resource_ref=$2::uuid::text)
 ) candidates WHERE value IS NOT NULL LIMIT 1001
 )
 SELECT CASE WHEN count(*)>1000 OR coalesce(sum(octet_length(body)),0)>8388608 THEN true
 ELSE EXISTS(SELECT 1 FROM docs WHERE (
   EXISTS(SELECT 1 FROM regexp_matches(body,
     '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}','g') AS hit(value)
     WHERE hit.value[1]=ANY($3::text[]))
   OR strpos(body,$4)>0 OR (strpos(body,$5)>0 AND strpos(body,$6)>0)
 )) END FROM docs"""


async def dependencies(tx: Tx, tenant: UUID, row: Row) -> list[Dependency]:
    if not await _known_fk_schema(tx):
        return [_UNKNOWN]
    dsid = row["id"]
    source = row["source_id"]
    physical = json.loads(row["physical"])
    schema, table = physical.get("schema"), physical.get("table")
    target = f"{schema}.{table}" if isinstance(schema, str) and isinstance(table, str) else None
    full_name = f"{row['space']}.{row['name']}"
    raw_native = physical.get("native_identity")
    native = (
        json.dumps({k: v for k, v in raw_native.items() if k != "config_version"})
        if isinstance(raw_native, dict)
        else None
    )
    refs = await tx.fetch(_DIRECT, tenant, dsid, source, target, full_name, native)
    if len(refs) > _MAX_REFS:
        return [_UNKNOWN]
    found = {Dependency(r["kind"], r["id"], r["name"]) for r in refs}
    sqls = await tx.fetch(_SQL, tenant, dsid)
    if len(sqls) > _MAX_REFS:
        return [_UNKNOWN]
    if sum(len(r["sql"]) for r in sqls if isinstance(r["sql"], str)) > 8 * 1024 * 1024:
        return [_UNKNOWN]
    for ref in sqls:
        result = logical_reference(ref["sql"], full_name)
        if result is None:
            found.add(_UNKNOWN)
        elif result:
            found.add(Dependency(ref["kind"], ref["id"], ref["name"]))
    column_ids = [
        str(r["id"])
        for r in await tx.fetch(
            "SELECT id FROM df.dataset_columns WHERE tenant_id=$1 AND dataset_id=$2 LIMIT 10001",
            tenant,
            dsid,
        )
    ]
    if len(column_ids) > 10000:
        return [_UNKNOWN]
    if await tx.fetchval(
        _JSON, tenant, dsid, [str(dsid), *column_ids], full_name, row["space"], row["name"]
    ):
        found.add(_UNKNOWN)
    if await tx.fetchval(
        "SELECT to_regclass('df.ai_embeddings') IS NOT NULL"
    ) and await tx.fetchval(
        """SELECT EXISTS(SELECT 1 FROM df.ai_embeddings WHERE tenant_id=$1 AND
        ((kind='dataset' AND ref=$2::uuid::text) OR (kind='column' AND ref=ANY($3::text[]))))""",
        tenant,
        dsid,
        column_ids,
    ):
        found.add(_UNKNOWN)
    return sorted(found, key=lambda ref: (ref.kind, ref.id or ""))


async def visible_dependencies(
    tx: Tx, snapshot: Snapshot, refs: list[Dependency]
) -> list[dict[str, str | None]]:
    """Disclose a dependency only through the current resource discovery policy."""
    now = await tx.fetchval("SELECT clock_timestamp()")
    datasets = {str(ds.id): ds for ds in snapshot.datasets}
    visible: list[dict[str, str | None]] = []
    hidden = False
    for ref in refs:
        allowed = False
        if ref.id is not None:
            if ref.kind == "dataset" and (ds := datasets.get(ref.id)) is not None:
                allowed = decide(
                    snapshot.principal, ds, "discover", snapshot.grants, now
                ).discoverable
            elif ref.kind in ("action", "data_api", "dashboard"):
                allowed = decide_resource(
                    snapshot.principal, ref.kind, ref.id, "discover", snapshot.grants, now
                )
        if allowed:
            visible.append({"kind": ref.kind, "id": ref.id, "name": ref.name, "effect": "blocked"})
        else:
            hidden = True
    if hidden:
        visible.append({"kind": "dependency", "id": None, "name": None, "effect": "blocked"})
    return visible
