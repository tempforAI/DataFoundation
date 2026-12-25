"""Current complete PostgreSQL source-object discovery, projected by live ACL.

Only stored catalog metadata is read; no connector call, credential or row data.
A registered direct dataset's hidden columns cannot leak through this listing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlglot import exp

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.logs import redact_text
from datafoundation.policy.decision import ColumnRule, PolicyError, decide, decide_resource
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database, Tx
from datafoundation.tenancy.principal import Principal

from .direct_generation import binding_identity, invalid_originals, original_discovery
from .native_identity import BoundIdentity, parse_bound
from .repository import SourceConflict
from .service import _active, _policy_snapshot


class ObjectListFailure(RuntimeError):
    def __init__(self, code: str = "source_not_found") -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Projection:
    # None means a source object without a registered direct dataset.
    columns: frozenset[str] | None
    estimates: bool
    registered: UUID | None = None


async def _projections(
    tx: Tx,
    p: Principal,
    snap: Snapshot,
    source: UUID,
    version: int,
    observed: dict[tuple[str, str], BoundIdentity | None],
) -> dict[tuple[str, str], Projection | None]:
    rows = await tx.fetch(
        """SELECT id,origin,physical->>'schema' AS schema_name,
        physical->>'table' AS table_name,physical::text,required_filters FROM df.datasets
        WHERE tenant_id=$1 AND source_id=$2 AND kind='federated'
        ORDER BY id LIMIT 2001""",
        p.tenant_id,
        source,
    )
    if len(rows) > 2000 or any(row["origin"] != "table" for row in rows):
        # Stored view SQL dependencies are not yet proven; do not guess its
        # protected source-column lineage.
        raise ObjectListFailure()
    if not rows:
        return {}
    evidence = {row["id"]: original_discovery(row["physical"], version) for row in rows}
    invalid = await invalid_originals(
        tx, p.tenant_id, source, version, {item for item in evidence.values() if item is not None}
    )
    columns = await tx.fetch(
        """SELECT id,dataset_id,name,source_column,sensitivity,removed_at,
        sensitivity_pending,suspected_credential,is_system FROM df.dataset_columns
        WHERE tenant_id=$1 AND dataset_id=ANY($2::uuid[]) LIMIT 100001""",
        p.tenant_id,
        [row["id"] for row in rows],
    )
    if len(columns) > 100_000:
        raise ObjectListFailure()
    grouped: dict[UUID, list[Any]] = {}
    for column in columns:
        grouped.setdefault(column["dataset_id"], []).append(column)
    by_id = {ds.id: ds for ds in snap.datasets}
    projections: dict[tuple[str, str], Projection | None] = {}
    blocked_by_object: dict[tuple[str, str], set[str]] = {}
    now = SYSTEM_CLOCK.now()
    for row in rows:
        key = (row["schema_name"], row["table_name"])
        if not all(isinstance(value, str) and value for value in key):
            raise ObjectListFailure()
        if key in projections and projections[key] is None:
            continue
        if (
            evidence[row["id"]] is None
            or evidence[row["id"]] in invalid
            or observed.get(key) is None
            or binding_identity(row["physical"], version) != observed[key]
        ):
            projections[key] = None
            continue
        ds = by_id.get(row["id"])
        if ds is None:
            projections[key] = None
            continue
        discover = decide(snap.principal, ds, "discover", snap.grants, now)
        if not discover.allowed or not discover.discoverable:
            projections[key] = None
            continue
        allowed = set()
        blocked = blocked_by_object.setdefault(key, set())
        for column in grouped.get(ds.id, []):
            raw = column["source_column"] or column["name"]
            if (
                column["sensitivity"] == "secret"
                or column["removed_at"] is not None
                or column["sensitivity_pending"]
                or column["suspected_credential"]
                or column["is_system"]
                or discover.cols.get(column["id"], ColumnRule.HIDDEN) == ColumnRule.HIDDEN
            ):
                blocked.add(raw)
            else:
                allowed.add(raw)
        query = decide(snap.principal, ds, "query", snap.grants, now)
        estimate = (
            query.allowed
            and query.rows == exp.true()
            and not query.relations
            and not row["required_filters"]
        )
        previous = projections.get(key)
        if previous is not None:
            if previous.columns is None:
                raise ObjectListFailure()
            allowed &= previous.columns
            estimate = estimate and previous.estimates
        allowed -= blocked
        projections[key] = (
            Projection(frozenset(allowed), estimate, ds.id if previous is None else None)
            if allowed
            else None
        )
    return projections


def _comment(value: str, allowed: bool) -> str:
    # Registered object comments can refer to protected columns even when
    # their own metadata is visible. Never expose those unstructured strings.
    return redact_text(value)[:1000] if allowed else ""


def _visible_diff(
    raw: object, visible: dict[tuple[str, str], Projection], manage: bool
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    result: dict[str, Any] = {"complete": raw.get("complete") is True}
    if not manage or not result["complete"]:
        return result
    # Removed objects/fields have no current visibility proof. Do not echo
    # them, old types or raw source comments in the discovery summary.
    added = []
    added_rows = raw.get("tables_added")
    for value in added_rows if isinstance(added_rows, list) else []:
        if (
            isinstance(value, list)
            and len(value) == 2
            and all(isinstance(part, str) for part in value)
            and tuple(value) in visible
        ):
            added.append(value)
    changed = []
    changed_rows = raw.get("columns_changed")
    for value in changed_rows if isinstance(changed_rows, list) else []:
        if not isinstance(value, dict):
            continue
        key = (value.get("schema"), value.get("table"))
        if not all(isinstance(part, str) for part in key) or key not in visible:
            continue
        projection = visible[key]
        fields = {}
        for field in ("columns_added", "types_changed"):
            raw_names = value.get(field)
            names = [
                name
                for name in (raw_names if isinstance(raw_names, list) else [])
                if isinstance(name, str)
                and (projection.columns is None or name in projection.columns)
            ]
            if names:
                fields[field] = names
        if fields:
            changed.append({"schema": key[0], "table": key[1], **fields})
    if added:
        result["tables_added"] = added
    if changed:
        result["columns_changed"] = changed
    return result


async def list_objects(
    db: Database,
    p: Principal,
    source: UUID,
    *,
    q: str = "",
    kind: str | None = None,
    include_columns: bool = False,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    if not 1 <= limit <= 100 or not 0 <= offset <= 100_000 or len(q) > 100:
        raise ObjectListFailure("validation_failed")
    try:
        async with db.in_tenant(p.tenant_id) as tx:
            await _active(tx, p)
            snap = await _policy_snapshot(tx, p)
            await tx.fetchval(
                "SELECT id FROM df.web_sessions WHERE tenant_id=$1 AND id=$2 FOR SHARE",
                p.tenant_id,
                p.session_id,
            )
            await _active(tx, p)
            now = SYSTEM_CLOCK.now()
            if not decide_resource(
                snap.principal, "source", str(source), "discover", snap.grants, now
            ):
                raise ObjectListFailure()
            # Source manage requires the current feature as well as resource
            # action; no trusting a previously resolved feature alone.
            feature = await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.org_members m WHERE m.id=$1 AND m.status='active'
                AND (m.identity='owner' OR EXISTS(SELECT 1 FROM df.feature_grants f
                  WHERE 'df.source.manage'=ANY(f.features) AND (f.role_key=m.identity OR
                  f.role_key IN(SELECT role_key FROM df.org_member_roles WHERE user_id=m.id)))))""",
                p.user_id,
            )
            manage = (
                p.has("df.source.manage")
                and bool(feature)
                and decide_resource(
                    snap.principal, "source", str(source), "manage", snap.grants, now
                )
            )
            current = await tx.fetchrow(
                """SELECT type,config_version FROM df.sources WHERE tenant_id=$1
                AND id=$2 AND lifecycle<>'deleted' FOR SHARE""",
                p.tenant_id,
                source,
            )
            if current is None or current["type"] != "postgresql":
                raise ObjectListFailure()
            discovery = await tx.fetchrow(
                """SELECT id,seq,finished_at,truncated,diff::text,config_version
                FROM df.source_discoveries WHERE tenant_id=$1 AND source_id=$2
                AND status='succeeded' ORDER BY seq DESC LIMIT 1""",
                p.tenant_id,
                source,
            )
            if (
                discovery is None
                or discovery["truncated"]
                or discovery["finished_at"] is None
                or discovery["config_version"] != current["config_version"]
            ):
                raise ObjectListFailure()
            objects = await tx.fetch(
                """SELECT id,schema_name,object_name,object_kind,row_estimate,bytes_estimate,
                primary_key,comment,hidden,native_identity::text FROM df.source_objects
                WHERE tenant_id=$1 AND discovery_id=$2 ORDER BY schema_name,object_name,id
                LIMIT 5001""",
                p.tenant_id,
                discovery["id"],
            )
            if len(objects) > 5000:
                raise ObjectListFailure()
            observed = {
                (row["schema_name"], row["object_name"]): parse_bound(
                    row["native_identity"], current["config_version"]
                )
                for row in objects
            }
            registered = await _projections(
                tx, p, snap, source, current["config_version"], observed
            )
            visible: dict[tuple[str, str], Projection] = {}
            matching = []
            needle = q.casefold()
            for row in objects:
                key = (row["schema_name"], row["object_name"])
                projection = registered.get(key, Projection(None, True))
                if projection is None:
                    continue
                visible[key] = projection
                if kind is not None and row["object_kind"] != kind:
                    continue
                if needle and needle not in ".".join(key).casefold():
                    continue
                matching.append((row, projection))
            total = len(matching)
            page = matching[offset : offset + limit]
            by_object: dict[UUID, list[dict[str, Any]]] = {}
            if include_columns and page:
                unrestricted = [row["id"] for row, pr in page if pr.columns is None]
                permitted = [
                    (row["id"], name)
                    for row, pr in page
                    if pr.columns is not None
                    for name in pr.columns
                ]
                raw_columns = await tx.fetch(
                    """SELECT object_id,ordinal,name,native_type,logical_type,
                    nullable,comment,inferred FROM df.source_object_columns
                    WHERE tenant_id=$1 AND object_id=ANY($2::uuid[])
                    AND (object_id=ANY($3::uuid[]) OR (object_id,name) IN
                       (SELECT * FROM unnest($4::uuid[],$5::text[])))
                    ORDER BY object_id,ordinal LIMIT 5001""",
                    p.tenant_id,
                    [row["id"] for row, _ in page],
                    unrestricted,
                    [key for key, _ in permitted],
                    [name for _, name in permitted],
                )
                if len(raw_columns) > 5000:
                    raise ObjectListFailure("validation_failed")
                page_projection = {row["id"]: projection for row, projection in page}
                for column in raw_columns:
                    projection = page_projection[column["object_id"]]
                    if projection.columns is not None and column["name"] not in projection.columns:
                        continue
                    # Do not expose original ordinal gaps that count hidden
                    # source columns through an otherwise restricted listing.
                    grouped = by_object.setdefault(column["object_id"], [])
                    grouped.append(
                        {
                            "ordinal": len(grouped) + 1,
                            "name": column["name"],
                            "native_type": column["native_type"],
                            "logical_type": column["logical_type"],
                            "nullable": column["nullable"],
                            "comment": _comment(
                                column["comment"], manage and projection.columns is None
                            ),
                            "inferred": column["inferred"],
                        }
                    )
            items = []
            for row, projection in page:
                pk = row["primary_key"]
                if projection.columns is not None and not set(pk) <= projection.columns:
                    pk = []
                item = {
                    "id": row["id"],
                    "schema_name": row["schema_name"],
                    "object_name": row["object_name"],
                    "object_kind": row["object_kind"],
                    "row_estimate": row["row_estimate"] if projection.estimates else None,
                    "bytes_estimate": row["bytes_estimate"] if projection.estimates else None,
                    "primary_key": pk,
                    "comment": _comment(row["comment"], manage and projection.columns is None),
                    "hidden": row["hidden"],
                    "registered_dataset_id": projection.registered,
                    "columns": by_object.get(row["id"], []) if include_columns else None,
                }
                items.append(item)
            result = {
                "discovery": {
                    "id": discovery["id"],
                    "seq": discovery["seq"],
                    "finished_at": discovery["finished_at"],
                    "truncated": False,
                    "diff": _visible_diff(
                        json.loads(discovery["diff"]) if discovery["diff"] else None,
                        visible,
                        manage,
                    ),
                },
                "items": items,
                "total": total,
            }
            if len(json.dumps(result, default=str, ensure_ascii=False).encode()) > 2 * 1024 * 1024:
                raise ObjectListFailure("validation_failed")
            return result
    except (SourceConflict, PolicyError):
        raise ObjectListFailure() from None
