"""Permission routes, registered with the application page-route guard (12 §3.1, §3.6)."""

from __future__ import annotations

import csv
import io
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from email import policy as email_policy
from email.parser import BytesParser
from typing import cast
from uuid import UUID, uuid4

from fastapi import APIRouter, Query, Request, Response
from pydantic import Field

from datafoundation.api.errors import ApiError
from datafoundation.api.routes import API_PREFIX, LOGIN, RouteSpec, current_principal, page_route
from datafoundation.policy.attributes import (
    AttributeDefinition,
    delete_attribute,
    save_attribute_definition,
    set_attribute_values,
)
from datafoundation.policy.catalog import permission_catalog
from datafoundation.policy.decision import Grant, PolicyError
from datafoundation.policy.explain import (
    dataset_for,
)
from datafoundation.policy.permission_routes import register_permission_routes
from datafoundation.policy.repository import (
    Snapshot,
    _ancestors,
    _attrs,
    _grant,
    _json,
    load_snapshot_tx,
)
from datafoundation.policy.route_context import Body, _as_list, _db, _error, _now, _snapshot
from datafoundation.policy.service import (
    _resource_exists,
    _subject_exists,
    delete_grant,
    save_grant,
    set_role_features,
)
from datafoundation.store import Tx
from datafoundation.store.db import Row
from datafoundation.tenancy.features import FEATURES

router = APIRouter(prefix=API_PREFIX, tags=["policy"])
_READ = RouteSpec(feature="df.policy.manage", mutating=False)
_WRITE = RouteSpec(feature="df.policy.manage", mutating=True)


class Ref(Body):
    type: str
    ref: str | None = None


class GrantInput(Body):
    subject: Ref
    resource: Ref
    actions: list[str] = Field(min_length=1, max_length=5)
    row_filter: dict[str, object] | None = None
    column_default: str = "by_sensitivity"
    column_rules: dict[str, str] | None = None
    channels: list[str] | None = None
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    note: str = Field(default="", max_length=500)
    version: int | None = Field(default=None, ge=1)


class FeatureInput(Body):
    features: list[str]


class AttributeInput(Body):
    key: str
    label: str
    value_type: str
    multi: bool = False
    source: str
    dept_map: dict[UUID, tuple[object, ...]] | None = None
    inherit_down: bool = True
    description: str = ""


class AttributePatch(Body):
    label: str | None = None
    value_type: str | None = None
    multi: bool | None = None
    source: str | None = None
    dept_map: dict[UUID, tuple[object, ...]] | None = None
    inherit_down: bool | None = None
    description: str | None = None


class ValuesInput(Body):
    value_list: tuple[object, ...] = Field(min_length=1, max_length=100)


def _filter_columns(node: object, names: Mapping[str, str], depth: int = 1) -> object:
    if node is None:
        return None
    if depth > 6 or not isinstance(node, dict):
        raise PolicyError("invalid filter")
    if set(node) in ({"all"}, {"any"}):
        key = next(iter(node))
        value = node[key]
        if not isinstance(value, list) or not 1 <= len(value) <= 20:
            raise PolicyError("invalid filter")
        return {key: [_filter_columns(x, names, depth + 1) for x in value]}
    if set(node) == {"not"}:
        return {"not": _filter_columns(node["not"], names, depth + 1)}
    if set(node) == {"inherit_object"}:
        value = node["inherit_object"]
        if not isinstance(value, dict) or not isinstance(value.get("columns"), list):
            raise PolicyError("invalid filter")
        if not all(isinstance(x, str) for x in value["columns"]):
            raise PolicyError("invalid filter")
        return {
            "inherit_object": dict(value) | {"columns": [names.get(x, x) for x in value["columns"]]}
        }
    if not isinstance(node.get("col"), str):
        raise PolicyError("invalid filter column")
    return dict(node) | {"col": names.get(node["col"], node["col"])}


def _input_grant(body: GrantInput, snap: Snapshot, grant_id: UUID) -> Grant:
    resource_ref = body.resource.ref
    rules = body.column_rules or {}
    row_filter: object = body.row_filter
    if body.resource.type == "dataset":
        ds = dataset_for(snap, resource_ref or "")
        resource_ref = str(ds.id)
        names = {c.name: str(c.id) for c in ds.columns if not c.removed and not c.is_system}
        rules = {names.get(k, k): v for k, v in rules.items()}
        row_filter = _filter_columns(row_filter, names)
    return Grant(
        snap.principal.tenant_id,
        grant_id,
        body.subject.type,
        body.subject.ref,
        body.resource.type,
        resource_ref,
        frozenset(body.actions),
        row_filter,
        body.column_default,
        rules,
        None if body.channels is None else frozenset(body.channels),
        body.valid_from,
        body.valid_until,
    )


async def _grant_view(tx: Tx, row: Row, snap: Snapshot, now: datetime) -> dict[str, object]:
    g = _grant(row, snap.principal.tenant_id)
    ds = next((x for x in snap.datasets if str(x.id) == g.resource_ref), None)
    names = {str(c.id): c.name for c in ds.columns if not c.is_system or c.removed} if ds else {}
    dangling = not await _subject_exists(tx, g) or not await _resource_exists(tx, g, snap)
    status = (
        "dangling"
        if dangling
        else "pending"
        if g.valid_from and g.valid_from > now
        else "expired"
        if g.valid_until and g.valid_until <= now
        else "active"
    )
    return {
        "id": g.id,
        "subject": {"type": g.subject_type, "ref": g.subject_ref},
        "resource": {"type": g.resource_type, "ref": g.resource_ref},
        "actions": row["actions"],
        "column_default": g.column_default,
        "row_filter": _filter_columns(g.row_filter, names),
        "column_rules": {names.get(k, k): v for k, v in g.column_rules.items()},
        "channels": row["channels"],
        "valid_from": g.valid_from,
        "valid_until": g.valid_until,
        "note": row["note"],
        "version": row["version"],
        "status": status,
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
    }


async def _read_grant(request: Request, grant_id: UUID) -> dict[str, object]:
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        try:
            snap = await load_snapshot_tx(tx, p.tenant_id, p.user_id, "web")
            row = await tx.fetchrow("SELECT * FROM df.grants WHERE id=$1", grant_id)
            if row is None:
                raise ApiError("grant_not_found")
            return await _grant_view(tx, row, snap, _now(request))
        except PolicyError as exc:
            raise _error(exc) from None


@page_route(router, "GET", "/permission-catalog", spec=LOGIN)
async def catalog() -> dict[str, object]:
    return {"items": permission_catalog()}


@page_route(router, "GET", "/grants", spec=_READ)
async def grants(
    request: Request,
    resource_type: str | None = None,
    resource_ref: str | None = None,
    subject_type: str | None = None,
    subject_ref: str | None = None,
    status: str | None = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> dict[str, object]:
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        try:
            snap = await load_snapshot_tx(tx, p.tenant_id, p.user_id, "web")
            ds = (
                dataset_for(snap, resource_ref)
                if resource_type == "dataset" and resource_ref
                else None
            )
            rows = await tx.fetch(
                """SELECT * FROM df.grants WHERE ($1::text IS NULL OR subject_type=$1)
                   AND ($2::text IS NULL OR subject_ref=$2) ORDER BY created_at,id LIMIT 5001""",
                subject_type,
                subject_ref,
            )
            items = []
            for row in rows:
                g = _grant(row, p.tenant_id)
                covered = ds is not None and (
                    (g.resource_type == "dataset" and g.resource_ref == str(ds.id))
                    or (g.resource_type == "space" and g.resource_ref == ds.space)
                    or g.resource_type == "all"
                )
                if not covered and (
                    (resource_type is not None and g.resource_type != resource_type)
                    or (resource_ref is not None and g.resource_ref != resource_ref)
                ):
                    continue
                view = await _grant_view(tx, row, snap, _now(request))
                if status is None or view["status"] == status:
                    items.append(view)
            return {"items": items[offset : offset + limit], "total": len(items)}
        except PolicyError as exc:
            raise _error(exc) from None


@page_route(router, "GET", "/grants/{grant_id}", spec=_READ)
async def grant_get(request: Request, grant_id: UUID) -> dict[str, object]:
    return await _read_grant(request, grant_id)


async def _save(request: Request, body: GrantInput, grant_id: UUID) -> dict[str, object]:
    snap = await _snapshot(request)
    try:
        g = _input_grant(body, snap, grant_id)
        result = await save_grant(
            _db(request),
            snap.principal.tenant_id,
            current_principal(request).user_id,
            g,
            expected_version=body.version,
            note=body.note,
        )
    except PolicyError as exc:
        raise _error(exc, "grant_invalid") from None
    return await _read_grant(request, result.id)


@page_route(router, "POST", "/grants", spec=_WRITE, status_code=201)
async def grant_create(request: Request, body: GrantInput) -> dict[str, object]:
    if body.version is not None:
        raise ApiError("grant_invalid")
    return await _save(request, body, uuid4())


@page_route(router, "PUT", "/grants/{grant_id}", spec=_WRITE)
async def grant_update(request: Request, grant_id: UUID, body: GrantInput) -> dict[str, object]:
    if body.version is None:
        raise ApiError("grant_invalid")
    return await _save(request, body, grant_id)


@page_route(router, "DELETE", "/grants/{grant_id}", spec=_WRITE, status_code=204)
async def grant_delete(request: Request, grant_id: UUID, version: int = Query(ge=1)) -> Response:
    p = current_principal(request)
    try:
        await delete_grant(_db(request), p.tenant_id, p.user_id, grant_id, version)
    except PolicyError as exc:
        raise _error(exc) from None
    return Response(status_code=204)


async def _feature_rows(request: Request) -> list[dict[str, object]]:
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        rows = await tx.fetch(
            """SELECT COALESCE(r.key,f.role_key) AS role_key,r.name,r.builtin,
                      COALESCE(f.features,'{}'::text[]) AS features,
                      r.key IS NULL AS dangling,
                      (SELECT count(*) FROM df.org_member_roles mr
                        WHERE mr.role_key=COALESCE(r.key,f.role_key)) AS member_count
                 FROM df.org_roles r FULL JOIN df.feature_grants f
                 ON r.tenant_id=f.tenant_id AND r.key=f.role_key
                 WHERE COALESCE(r.key,f.role_key)<>'external' ORDER BY role_key"""
        )
        return [
            {
                "role_key": r["role_key"],
                "role_name": r["name"] or r["role_key"],
                "builtin": bool(r["builtin"]),
                "member_count": r["member_count"],
                "features": list(FEATURES) if r["role_key"] == "owner" else r["features"],
                "editable": r["role_key"] != "owner" and not r["dangling"],
                "dangling": r["dangling"],
            }
            for r in rows
        ]


@page_route(router, "GET", "/feature-grants", spec=_READ)
async def feature_list(request: Request) -> dict[str, object]:
    return {"items": await _feature_rows(request)}


@page_route(router, "PUT", "/feature-grants/{role_key}", spec=_WRITE)
async def feature_set(request: Request, role_key: str, body: FeatureInput) -> dict[str, object]:
    p = current_principal(request)
    try:
        await set_role_features(
            _db(request), p.tenant_id, p.user_id, role_key, frozenset(body.features)
        )
    except PolicyError as exc:
        raise _error(exc, "validation_failed") from None
    return next(row for row in await _feature_rows(request) if row["role_key"] == role_key)


def _definition(body: AttributeInput) -> AttributeDefinition:
    return AttributeDefinition(
        body.key,
        body.label,
        body.value_type,
        body.source,
        body.multi,
        body.dept_map or {},
        body.inherit_down,
        body.description,
    )


def _attribute_view(row: Row) -> dict[str, object]:
    return {
        key: _json(row[key]) if key == "dept_map" else row[key]
        for key in (
            "id",
            "key",
            "label",
            "value_type",
            "multi",
            "source",
            "dept_map",
            "inherit_down",
            "description",
            "created_at",
            "updated_at",
        )
    }


async def _read_attribute(request: Request, aid: UUID) -> Row:
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        found = await tx.fetchrow("SELECT * FROM df.user_attributes WHERE id=$1", aid)
    if found is None:
        raise ApiError("attribute_not_found")
    return found


@page_route(router, "GET", "/user-attributes", spec=_READ)
async def attribute_list(
    request: Request, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)
) -> dict[str, object]:
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        rows = await tx.fetch(
            "SELECT * FROM df.user_attributes ORDER BY key LIMIT $1 OFFSET $2", limit, offset
        )
        count = await tx.fetchval("SELECT count(*) FROM df.user_attributes")
    return {"items": [_attribute_view(row) for row in rows], "total": count}


@page_route(router, "POST", "/user-attributes", spec=_WRITE, status_code=201)
async def attribute_create(request: Request, body: AttributeInput) -> dict[str, object]:
    p = current_principal(request)
    try:
        aid = await save_attribute_definition(
            _db(request), p.tenant_id, p.user_id, _definition(body)
        )
    except PolicyError as exc:
        raise _error(exc, "validation_failed") from None
    return _attribute_view(await _read_attribute(request, aid))


@page_route(router, "PATCH", "/user-attributes/{aid}", spec=_WRITE)
async def attribute_update(request: Request, aid: UUID, body: AttributePatch) -> dict[str, object]:
    p = current_principal(request)
    old = await _read_attribute(request, aid)
    attrs = {k: _json(old[k]) if k == "dept_map" else old[k] for k in AttributeInput.model_fields}
    attrs.update(body.model_dump(exclude_unset=True))
    try:
        out = AttributeInput.model_validate(attrs)
        await save_attribute_definition(
            _db(request), p.tenant_id, p.user_id, _definition(out), attribute_id=aid
        )
    except ValueError as exc:
        if isinstance(exc, PolicyError):
            raise _error(exc, "validation_failed") from None
        raise ApiError("validation_failed") from None
    return _attribute_view(await _read_attribute(request, aid))


@page_route(router, "DELETE", "/user-attributes/{aid}", spec=_WRITE, status_code=204)
async def attribute_delete(request: Request, aid: UUID) -> Response:
    p = current_principal(request)
    await _read_attribute(request, aid)
    try:
        await delete_attribute(_db(request), p.tenant_id, p.user_id, aid)
    except PolicyError as exc:
        raise _error(exc) from None
    return Response(status_code=204)


async def _value_rows(
    request: Request,
    aid: UUID,
    q: str,
    limit: int,
    offset: int,
    *,
    target: UUID | None = None,
) -> dict[str, object]:
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        attribute = await tx.fetchrow("SELECT key,source FROM df.user_attributes WHERE id=$1", aid)
        if attribute is None:
            raise ApiError("attribute_not_found")
        departments = {
            r["id"]: r for r in await tx.fetch("SELECT id,parent_id,code FROM df.org_departments")
        }
        rows = await tx.fetch(
            """SELECT id,name,email,department_id FROM df.org_members
               WHERE ($1::uuid IS NULL OR id=$1) AND ($2='' OR strpos(lower(name),lower($2))>0
                    OR strpos(lower(email),lower($2))>0) ORDER BY name,id LIMIT $3 OFFSET $4""",
            target,
            q,
            limit,
            offset,
        )
        count = await tx.fetchval(
            """SELECT count(*) FROM df.org_members WHERE ($1::uuid IS NULL OR id=$1)
               AND ($2='' OR strpos(lower(name),lower($2))>0
                    OR strpos(lower(email),lower($2))>0)""",
            target,
            q,
        )
        items = []
        for row in rows:
            vals = await _attrs(
                tx, row["id"], _ancestors(row["department_id"], departments), departments
            )
            items.append(
                {
                    "user_id": row["id"],
                    "name": row["name"],
                    "email": row["email"],
                    "value_list": _as_list(vals.get(attribute["key"])),
                    "source": attribute["source"],
                }
            )
        return {"items": items, "total": count}


@page_route(router, "GET", "/user-attributes/{aid}/values", spec=_READ)
async def attribute_values(
    request: Request,
    aid: UUID,
    q: str = "",
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> dict[str, object]:
    return await _value_rows(request, aid, q, limit, offset)


@page_route(router, "PUT", "/user-attributes/{aid}/values/{user_id}", spec=_WRITE)
async def attribute_value_set(
    request: Request, aid: UUID, user_id: UUID, body: ValuesInput
) -> dict[str, object]:
    p = current_principal(request)
    row = await _read_attribute(request, aid)
    if row["source"] != "manual":
        raise ApiError("validation_failed")
    try:
        await set_attribute_values(
            _db(request), p.tenant_id, p.user_id, aid, {user_id: body.value_list}
        )
    except PolicyError as exc:
        raise _error(exc, "validation_failed") from None
    result = await _value_rows(request, aid, "", 1, 0, target=user_id)
    return cast(list[dict[str, object]], result["items"])[0]


@page_route(
    router, "DELETE", "/user-attributes/{aid}/values/{user_id}", spec=_WRITE, status_code=204
)
async def attribute_value_delete(request: Request, aid: UUID, user_id: UUID) -> Response:
    p = current_principal(request)
    await _read_attribute(request, aid)
    try:
        await set_attribute_values(_db(request), p.tenant_id, p.user_id, aid, {user_id: None})
    except PolicyError as exc:
        raise _error(exc, "validation_failed") from None
    return Response(status_code=204)


def _csv_value(value: str, typ: str) -> object:
    if typ == "number":
        try:
            d = Decimal(value)
            if d.is_finite():
                return int(d) if d == d.to_integral_value() else float(d)
        except (InvalidOperation, ValueError, OverflowError):
            pass
        raise ApiError("validation_failed")
    if typ == "boolean":
        if value.lower() not in {"true", "false"}:
            raise ApiError("validation_failed")
        return value.lower() == "true"
    return value


async def _csv_upload(request: Request) -> list[tuple[str, str]]:
    ctype = request.headers.get("content-type", "")
    if not ctype.startswith("multipart/form-data") or "\r" in ctype or "\n" in ctype:
        raise ApiError("bad_request")
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > 5 * 1024 * 1024 + 16384:
            raise ApiError("file_too_large")
    try:
        message = BytesParser(policy=email_policy.default).parsebytes(
            b"Content-Type: " + ctype.encode("ascii") + b"\r\n\r\n" + data
        )
        parts = list(message.iter_parts())
        if len(parts) != 1 or parts[0].get_content_disposition() != "form-data":
            raise ValueError
        payload = parts[0].get_payload(decode=True)
        if not isinstance(payload, bytes) or len(payload) > 5 * 1024 * 1024:
            raise ValueError
        text = payload.decode("utf-8-sig")
        if "\x00" in text:
            raise ValueError
        reader = csv.reader(io.StringIO(text), strict=True)
        if next(reader, None) != ["email", "value"]:
            raise ValueError
        rows: list[tuple[str, str]] = []
        for values in reader:
            if len(values) != 2 or len(rows) >= 1000:
                raise ValueError
            rows.append((values[0].strip().lower(), values[1]))
        if not rows:
            raise ValueError
        return rows
    except (UnicodeError, ValueError, csv.Error):
        raise ApiError("validation_failed") from None


@page_route(router, "POST", "/user-attributes/{aid}/import", spec=_WRITE)
async def attribute_import(request: Request, aid: UUID) -> dict[str, object]:
    p = current_principal(request)
    row = await _read_attribute(request, aid)
    if row["source"] != "import":
        raise ApiError("validation_failed")
    imported = await _csv_upload(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        members = await tx.fetch("SELECT id,lower(email) AS email FROM df.org_members")
    by_email: dict[str, list[UUID]] = {}
    for member in members:
        by_email.setdefault(member["email"], []).append(member["id"])
    values: dict[UUID, tuple[object, ...] | None] = {}
    for i, (email, value) in enumerate(imported, 2):
        found = by_email.get(email, [])
        if len(found) != 1 or found[0] in values:
            raise ApiError(
                "validation_failed", details=[{"field": f"line:{i}", "message": "成员不存在或重复"}]
            )
        values[found[0]] = tuple(
            _csv_value(x, row["value_type"])
            for x in (value.split(";") if row["multi"] else [value])
        )
    try:
        await set_attribute_values(_db(request), p.tenant_id, p.user_id, aid, values)
    except PolicyError as exc:
        raise _error(exc, "validation_failed") from None
    return {"imported": len(values), "users": len(values)}


register_permission_routes(router)
