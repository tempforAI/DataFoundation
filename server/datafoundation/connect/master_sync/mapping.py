"""Validated master synchronization definitions, based only on published integration contracts."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from datafoundation.policy.decision import DatasetSpec, Grant, PolicyPrincipal, VisibleSet
from datafoundation.policy.model_guard import authorize_model_inputs


class MappingError(ValueError):
    """A stable safe code, not an echoed user/source value."""

    def __init__(self, code: str = "mapping_invalid", *, property_key: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.property_key = property_key


_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_ZENS_KEY = re.compile(r"[a-z][a-z0-9]*(_[a-z0-9]+)*\Z")
_WRITABLE = {
    "text",
    "name",
    "textarea",
    "number",
    "age",
    "radio",
    "checkbox",
    "select",
    "cascader",
    "gender",
    "ethnicity",
    "date",
    "birthday",
    "identity",
    "phone",
    "email",
    "bank",
    "address",
    "member",
    "department",
}
_IDENTITY_TYPES = {
    "text",
    "name",
    "number",
    "phone",
    "email",
    "identity",
    "date",
    "select",
    "radio",
}
_UNIQUE = {"text", "name", "textarea", "number", "age", "identity", "phone", "email", "bank"}
_OPTIONS = {"radio", "checkbox", "select", "cascader", "gender", "ethnicity"}
_TRANSFORMS = {
    "value_map",
    "trim",
    "upper",
    "lower",
    "split",
    "concat",
    "parse_number",
    "parse_date",
    "timezone",
}


@dataclass(frozen=True)
class Property:
    key: str
    type: str
    config: Mapping[str, object] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class OntologyObject:
    key: str
    properties: Mapping[str, Property]
    identity: tuple[str, ...]
    identity_suspended: bool


@dataclass(frozen=True)
class IdentityPart:
    property: str
    column: str


@dataclass(frozen=True)
class Transform:
    kind: str
    args: Mapping[str, object] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class FieldMapping:
    property: str
    column: str | tuple[str, ...] | Mapping[str, str] | None = None
    constant: object = field(default=None, repr=False)
    has_constant: bool = False
    transform: Transform | None = None


@dataclass(frozen=True)
class DeletePolicy:
    mode: str = "none"
    property: str | None = None
    value: object = field(default=None, repr=False)
    unmark_value: object = field(default=None, repr=False)


@dataclass(frozen=True)
class MappingSpec:
    tenant_id: UUID
    id: UUID
    key: str
    name: str
    source_dataset_id: UUID
    object_type: str
    identity_mode: str
    identity_parts: tuple[IdentityPart, ...]
    fields: tuple[FieldMapping, ...]
    owner_id: UUID
    batch_size: int = 500
    filter_sql: str = field(default="", repr=False)
    delete_policy: DeletePolicy = DeletePolicy()
    enabled: bool = False


@dataclass(frozen=True)
class ValidatedMapping:
    spec: MappingSpec
    object: OntologyObject
    source_columns: Mapping[str, str]
    required_column_ids: frozenset[UUID]
    match: str


def parse_ontology(doc: object, key: str) -> OntologyObject:
    """Main contract 04 §4.9.1 / §4.5.3; never inspect implementation tables."""
    if (
        not isinstance(doc, dict)
        or type(doc.get("format")) is not int
        or doc["format"] != 1
        or not isinstance(doc.get("object_types"), list)
    ):
        raise MappingError()
    found = [x for x in doc["object_types"] if isinstance(x, dict) and x.get("key") == key]
    if len(found) != 1:
        raise MappingError()
    obj = found[0]
    if obj.get("status") == "archived" or not isinstance(obj.get("properties"), list):
        raise MappingError()
    sem = obj.get("semantics")
    if not isinstance(sem, dict):
        raise MappingError()
    identity = sem.get("identity", [])
    if identity is None:
        identity = []
    if (
        not isinstance(identity, list)
        or len(identity) > 3
        or not all(isinstance(x, str) and len(x) <= 64 and _ZENS_KEY.fullmatch(x) for x in identity)
        or len(set(identity)) != len(identity)
    ):
        raise MappingError()
    properties: dict[str, Property] = {}
    for item in obj["properties"]:
        if not isinstance(item, dict):
            raise MappingError()
        name, typ = item.get("key"), item.get("type")
        if (
            not isinstance(name, str)
            or len(name) > 64
            or not _ZENS_KEY.fullmatch(name)
            or not isinstance(typ, str)
            or name in properties
        ):
            raise MappingError()
        properties[name] = Property(name, typ, dict(item))
    return OntologyObject(key, properties, tuple(identity), sem.get("identity_suspended") is True)


def _source_family(engine_type: str) -> str:
    t = engine_type.upper()
    if t in {"VARCHAR", "UUID"}:
        return "string"
    if t in {
        "TINYINT",
        "SMALLINT",
        "INTEGER",
        "BIGINT",
        "HUGEINT",
        "UTINYINT",
        "USMALLINT",
        "UINTEGER",
        "UBIGINT",
        "UHUGEINT",
    }:
        return "integer"
    if t in {"DOUBLE", "FLOAT"} or t.startswith("DECIMAL("):
        return "number"
    if t == "BOOLEAN":
        return "boolean"
    if t == "DATE":
        return "date"
    if t.startswith("TIMESTAMP"):
        return "timestamp"
    if t == "JSON" or t.endswith("[]") or t.startswith(("LIST", "ARRAY")):
        return "array"
    raise MappingError()


def _refs(field: FieldMapping) -> tuple[str, ...]:
    col = field.column
    if isinstance(col, str):
        return (col,)
    if isinstance(col, tuple):
        return col
    if isinstance(col, Mapping):
        return tuple(col.values())
    return ()


def _transform_refs(transform: Transform | None) -> tuple[str, ...]:
    if transform is None:
        return ()
    kind, args = transform.kind, transform.args
    if kind not in _TRANSFORMS:
        raise MappingError()
    expected = {
        "trim": set(),
        "upper": set(),
        "lower": set(),
        "parse_number": set(),
        "parse_date": {"format"},
        "timezone": {"timezone"},
        "split": {"separator"},
        "value_map": {"map"},
        "concat": {"columns", "separator"},
    }
    if set(args) != expected[kind]:
        raise MappingError()
    if kind == "value_map":
        raw = args["map"]
        if (
            not isinstance(raw, dict)
            or len(raw) > 500
            or not all(isinstance(k, str) and len(k) <= 1000 for k in raw)
        ):
            raise MappingError()
    if kind in {"split", "concat"}:
        sep = args["separator"]
        if not isinstance(sep, str) or not 1 <= len(sep) <= 32:
            raise MappingError()
    if kind == "parse_date":
        fmt = args["format"]
        if not isinstance(fmt, str) or not 1 <= len(fmt) <= 100:
            raise MappingError()
    if kind == "timezone":
        tz = args["timezone"]
        try:
            if not isinstance(tz, str):
                raise ValueError
            ZoneInfo(tz)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise MappingError() from exc
    if kind == "concat":
        cols = args["columns"]
        if (
            not isinstance(cols, (list, tuple))
            or not 1 <= len(cols) <= 20
            or not all(isinstance(c, str) for c in cols)
        ):
            raise MappingError()
        return tuple(cols)
    return ()


def validate_mapping(
    spec: MappingSpec,
    ds: DatasetSpec,
    ontology: OntologyObject,
    *,
    filter_columns: frozenset[str] | None = None,
) -> ValidatedMapping:
    if (
        spec.tenant_id != ds.tenant_id
        or spec.source_dataset_id != ds.id
        or spec.object_type != ontology.key
        or not _KEY.fullmatch(spec.key)
        or len(spec.object_type) > 64
        or not _ZENS_KEY.fullmatch(spec.object_type)
        or spec.object_type.startswith("sys_")
        or not 1 <= len(spec.name) <= 50
        or not 1 <= spec.batch_size <= 500
        or not 1 <= len(spec.identity_parts) <= 3
        or len(spec.fields) > 500
        or len(spec.filter_sql) > 2000
    ):
        raise MappingError()
    columns = {c.name: c for c in ds.columns if not c.removed}
    refs: set[str] = set(filter_columns or ())
    if spec.filter_sql and filter_columns is None:
        # Caller must use the gateway's actual parser to supply all referenced filter columns.
        raise MappingError("filter_not_verified")
    identity_props = tuple(part.property for part in spec.identity_parts)
    if spec.identity_mode == "identity":
        if (
            ontology.identity_suspended
            or not ontology.identity
            or set(identity_props) != set(ontology.identity)
            or len(identity_props) != len(ontology.identity)
        ):
            raise MappingError()
        match = "$identity"
        by_property = {part.property: part for part in spec.identity_parts}
        spec = replace(spec, identity_parts=tuple(by_property[k] for k in ontology.identity))
    elif spec.identity_mode == "unique_property" and len(identity_props) == 1:
        prop = ontology.properties.get(identity_props[0])
        if (
            prop is None
            or prop.type not in _UNIQUE
            or prop.config.get("unique") is not True
            or prop.config.get("unique_suspended") is True
        ):
            raise MappingError()
        match = prop.key
    else:
        raise MappingError()
    for part in spec.identity_parts:
        prop = ontology.properties.get(part.property)
        allowed = _IDENTITY_TYPES if spec.identity_mode == "identity" else _UNIQUE
        if (
            prop is None
            or prop.type not in allowed
            or prop.type not in _WRITABLE
            or (prop.type == "select" and prop.config.get("multiple") is True)
        ):
            raise MappingError(property_key=part.property)
        refs.add(part.column)
    seen = set(identity_props)
    for item in spec.fields:
        prop = ontology.properties.get(item.property)
        if item.property in seen or prop is None or prop.type not in _WRITABLE:
            raise MappingError(property_key=item.property)
        seen.add(item.property)
        item_refs = _refs(item)
        transform_refs = _transform_refs(item.transform)
        if item.has_constant == bool(item_refs) or (not item.has_constant and not item_refs):
            raise MappingError(property_key=item.property)
        refs.update(item_refs)
        refs.update(transform_refs)
        if any(k not in columns for k in (*item_refs, *transform_refs)):
            raise MappingError(property_key=item.property)
        if item_refs and prop.type in _OPTIONS and item.transform is None:
            if any(_source_family(columns[k].engine_type) == "boolean" for k in item_refs):
                raise MappingError(property_key=item.property)
        if item_refs and prop.type in _OPTIONS and item.transform is not None:
            if any(_source_family(columns[k].engine_type) == "boolean" for k in item_refs):
                if item.transform.kind != "value_map":
                    raise MappingError(property_key=item.property)
        if prop.type == "date" and str(prop.config.get("date_type", "date")).endswith("range"):
            if len(item_refs) != 2 or not isinstance(item.column, tuple):
                raise MappingError(property_key=item.property)
        elif isinstance(item.column, tuple):
            raise MappingError(property_key=item.property)
        if isinstance(item.column, Mapping):
            if prop.type != "address" or not {"codes"} <= item.column.keys() <= {"codes", "detail"}:
                raise MappingError(property_key=item.property)
    if not refs <= columns.keys():
        raise MappingError()
    if spec.delete_policy.mode == "mark":
        # DB state only has irreversible digest, so missing source keys cannot be
        # reconstructed. No caller gets a false success or a physical-delete fallback.
        raise MappingError("delete_mark_requires_sealed_identity")
    if spec.delete_policy.mode != "none":
        raise MappingError()
    return ValidatedMapping(
        spec,
        ontology,
        {name: _source_family(columns[name].engine_type) for name in refs},
        frozenset(columns[name].id for name in refs),
        match,
    )


def authorize_mapping(
    mapping: ValidatedMapping,
    ds: DatasetSpec,
    principal: PolicyPrincipal,
    features: frozenset[str],
    grants: tuple[Grant, ...],
    now: datetime,
    *,
    visible_sets: Mapping[tuple[str, str], VisibleSet] | None = None,
) -> None:
    if (
        principal.tenant_id != mapping.spec.tenant_id
        or principal.user_id != mapping.spec.owner_id
        or "df.master_sync.manage" not in features
    ):
        raise MappingError("permission_denied")
    try:
        authorize_model_inputs(
            principal,
            {ds.id: ds},
            {ds.id: mapping.required_column_ids},
            grants,
            now,
            visible={ds.id: visible_sets or {}},
        )
    except ValueError as exc:
        raise MappingError("permission_denied") from exc


def mapping_document(spec: MappingSpec) -> dict[str, object]:
    identity = {
        "mode": spec.identity_mode,
        "parts": [{"property": p.property, "column": p.column} for p in spec.identity_parts],
    }
    fields: list[dict[str, object]] = []
    for f in spec.fields:
        item: dict[str, object] = {"property": f.property}
        if f.has_constant:
            item["constant"] = f.constant
        else:
            item["column"] = f.column
        if f.transform:
            item["transform"] = {"kind": f.transform.kind, **f.transform.args}
        fields.append(item)
    delete: dict[str, object] = {"mode": spec.delete_policy.mode}
    if spec.delete_policy.mode == "mark":
        delete["mark"] = {
            "property": spec.delete_policy.property,
            "value": spec.delete_policy.value,
        }
        if spec.delete_policy.unmark_value is not None:
            delete["unmark_value"] = spec.delete_policy.unmark_value
    return {
        "identity": identity,
        "fields": fields,
        "filter": spec.filter_sql,
        "delete_policy": delete,
        "batch_size": spec.batch_size,
    }


def canonical_json(value: object) -> bytes:
    try:
        return json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
    except (ValueError, TypeError) as exc:
        raise MappingError() from exc


def mapping_digest(spec: MappingSpec) -> bytes:
    doc = mapping_document(spec) | {
        "source": str(spec.source_dataset_id),
        "object": spec.object_type,
        "owner": str(spec.owner_id),
    }
    return hashlib.sha256(canonical_json(doc)).digest()
