"""Independent conversion preflight for 06 §8.3; ZenS is still final authority."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from datafoundation.connect.master_sync.mapping import (
    FieldMapping,
    MappingError,
    Property,
    Transform,
    ValidatedMapping,
)

_NUMERIC = {"integer", "number"}


@dataclass(frozen=True)
class OrgResolver:
    """Only active member/department UUIDs already resolved by trusted local org snapshot."""

    members: Mapping[str, tuple[UUID, ...]] = field(default_factory=dict, repr=False)
    departments: Mapping[str, tuple[UUID, ...]] = field(default_factory=dict, repr=False)

    def resolve(self, value: str, kind: str) -> str:
        mapping = self.members if kind == "member" else self.departments
        raw = mapping.get(value.lower() if kind == "member" else value, ())
        if len(raw) != 1:
            raise MappingError("member_not_found" if kind == "member" else "department_not_found")
        return str(raw[0])


@dataclass(frozen=True)
class ConversionContext:
    now: datetime
    source_timezone: str
    target_timezone: str
    organization: OrgResolver = OrgResolver()


def _scalar_text(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float, Decimal, date, datetime)):
        return str(value).strip()
    raise MappingError("type_mismatch")


def _number(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise MappingError("type_mismatch")
    text = str(value).strip()
    if len(text) > 1000 or not re.fullmatch(
        r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", text
    ):
        raise MappingError("number_invalid")
    try:
        d = Decimal(text)
        if not d.is_finite() or abs(d) >= Decimal("1e15") or abs(d.adjusted()) > 1000:
            raise InvalidOperation
        return d
    except (InvalidOperation, ValueError) as exc:
        raise MappingError("number_invalid") from exc


def _json_number(value: Decimal, digits: int | None) -> int | float:
    if digits is not None:
        if not 0 <= digits <= 10:
            raise MappingError("mapping_invalid")
        try:
            value = value.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
        except InvalidOperation as exc:
            raise MappingError("number_invalid") from exc
    canonical = _canonical_number(value)
    digits_only = canonical.lstrip("-").replace(".", "").lstrip("0").rstrip("0")
    if abs(value) >= Decimal("1e15") or len(digits_only) > 15:
        raise MappingError("number_invalid")
    if value == value.to_integral_value():
        return int(value)
    result = float(value)
    if not math.isfinite(result) or result == 0 and value != 0:
        raise MappingError("number_invalid")
    return result


def _canonical_number(value: Decimal) -> str:
    if value == 0:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _identity_card(value: str) -> str:
    v = value.upper()
    if not re.fullmatch(r"[0-9]{17}[0-9X]", v):
        raise MappingError("identity_invalid")
    try:
        born = datetime.strptime(v[6:14], "%Y%m%d")
        if born.strftime("%Y%m%d") != v[6:14]:
            raise ValueError
    except ValueError as exc:
        raise MappingError("identity_invalid") from exc
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    checksum = sum(int(x) * y for x, y in zip(v[:17], weights, strict=True)) % 11
    if "10X98765432"[checksum] != v[-1]:
        raise MappingError("identity_invalid")
    return v


def _options(prop: Property) -> list[Mapping[str, object]]:
    if prop.type == "gender":
        return [{"value": "1", "label": "男"}, {"value": "2", "label": "女"}]
    if prop.type == "ethnicity":
        # The published type contract defines stable numerical values 1–56.
        # Labels can be explicitly value-mapped; no local guess or lookup.
        return [{"value": str(x), "label": str(x)} for x in range(1, 57)]
    options = prop.config.get("options")
    if not isinstance(options, list) or not 1 <= len(options) <= 1000:
        raise MappingError()
    if not all(
        isinstance(x, dict) and isinstance(x.get("value"), str) and isinstance(x.get("label"), str)
        for x in options
    ):
        raise MappingError()
    return list(options)


def _match_option(value: object, options: Sequence[Mapping[str, object]]) -> Mapping[str, object]:
    text = _scalar_text(value)
    for key in ("value", "label"):
        matches = [x for x in options if x.get(key) == text]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise MappingError("option_not_found")
    raise MappingError("option_not_found")


def _localize(value: datetime, tz: ZoneInfo) -> datetime:
    a = value.replace(tzinfo=tz, fold=0)
    b = value.replace(tzinfo=tz, fold=1)
    if a.utcoffset() != b.utcoffset():
        raise MappingError("date_ambiguous")
    return a


def _date_value(value: object, prop: Property, ctx: ConversionContext) -> str | list[str]:
    grain = str(prop.config.get("date_type", "date"))
    if prop.type == "birthday":
        grain = "date"
    if grain.endswith("range"):
        if not isinstance(value, (tuple, list)) or len(value) != 2:
            raise MappingError("date_invalid")
        single = Property(
            prop.key, prop.type, dict(prop.config) | {"date_type": grain.removesuffix("range")}
        )
        lo = _date_value(value[0], single, ctx)
        hi = _date_value(value[1], single, ctx)
        if not isinstance(lo, str) or not isinstance(hi, str):
            raise MappingError("date_invalid")
        if (
            datetime.fromisoformat(lo) > datetime.fromisoformat(hi)
            if grain == "datetimerange"
            else lo > hi
        ):
            raise MappingError("date_invalid")
        return [lo, hi]
    if not isinstance(value, (date, datetime)):
        raise MappingError("type_mismatch")
    try:
        source = ZoneInfo(ctx.source_timezone)
        target = ZoneInfo(ctx.target_timezone)
        if isinstance(value, datetime):
            time = _localize(value, source) if value.tzinfo is None else value
            time = time.astimezone(target)
            day = time.date()
        else:
            day = value
            time = datetime.combine(day, datetime.min.time(), source).astimezone(target)
        today = ctx.now.astimezone(target).date()
        if (
            (prop.config.get("disable_future") is True or prop.type == "birthday")
            and day > today
            or prop.config.get("disable_past") is True
            and day < today
        ):
            raise MappingError("date_invalid")
        if grain == "year":
            return f"{day.year:04d}"
        if grain == "month":
            return f"{day.year:04d}-{day.month:02d}"
        if grain == "date":
            return day.isoformat()
        if grain == "datetime" and isinstance(value, datetime):
            return time.isoformat(timespec="seconds")
    except (ZoneInfoNotFoundError, OverflowError, ValueError) as exc:
        raise MappingError("date_invalid") from exc
    raise MappingError("date_invalid")


def _value_map_key(value: object) -> str:
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return _canonical_number(_number(value))
    return _scalar_text(value)


def _apply_transform(
    value: object,
    transform: Transform | None,
    row: Mapping[str, object],
    ctx: ConversionContext,
) -> object:
    if transform is None:
        return value
    kind, args = transform.kind, transform.args
    if kind == "concat":
        cols = args["columns"]
        sep = args["separator"]
        if not isinstance(cols, (list, tuple)) or not isinstance(sep, str):
            raise MappingError()
        if any(col not in row for col in cols):
            raise MappingError("source_column_missing")
        return sep.join(_scalar_text(row[col]) if row[col] is not None else "" for col in cols)
    if value is None:
        return None
    if kind in {"parse_date", "timezone"} and isinstance(value, tuple):
        return tuple(_apply_transform(x, transform, row, ctx) for x in value)
    if kind == "split" and isinstance(value, dict) and "codes" in value:
        return dict(value) | {"codes": _apply_transform(value["codes"], transform, row, ctx)}
    if kind == "value_map":
        mapping = args["map"]
        if not isinstance(mapping, dict):
            raise MappingError()
        key = _value_map_key(value)
        if isinstance(value, bool) and key not in mapping:
            raise MappingError("option_not_found")
        return mapping.get(key, value)
    if kind in {"trim", "upper", "lower"}:
        text = _scalar_text(value)
        return text.upper() if kind == "upper" else text.lower() if kind == "lower" else text
    if kind == "split":
        sep = args["separator"]
        if not isinstance(sep, str):
            raise MappingError()
        return _scalar_text(value).split(sep)
    if kind == "parse_number":
        return _number(value)
    if kind == "parse_date":
        fmt = args["format"]
        if not isinstance(fmt, str):
            raise MappingError()
        try:
            return datetime.strptime(_scalar_text(value), fmt)
        except ValueError as exc:
            raise MappingError("date_invalid") from exc
    if kind == "timezone":
        if not isinstance(value, datetime) or value.tzinfo is not None:
            raise MappingError("date_invalid")
        tz = args["timezone"]
        if not isinstance(tz, str):
            raise MappingError()
        try:
            return _localize(value, ZoneInfo(tz))
        except ZoneInfoNotFoundError as exc:
            raise MappingError("date_invalid") from exc
    raise MappingError()


def convert_property(
    prop: Property,
    value: object,
    source: str | None,
    ctx: ConversionContext,
    *,
    transformed: str | None = None,
) -> object:
    """Target property receives only documented JSON shapes. Null is an explicit clear."""
    if value is None:
        return None
    kind = prop.type
    if kind in {"text", "name", "textarea", "phone", "email", "bank", "identity"}:
        text = _scalar_text(value)
        defaults = {"text": 100, "name": 30, "textarea": 1000, "email": 100}
        limit = prop.config.get("max_length", defaults.get(kind, 1000))
        if not isinstance(limit, int) or len(text) > limit or "\x00" in text:
            raise MappingError("length_invalid")
        if kind in {"phone", "email", "bank", "identity"}:
            if source not in {"string", "integer", None}:
                raise MappingError("type_mismatch")
            if kind == "phone" and not re.fullmatch(
                r"(1[3-9][0-9]{9}|[0-9]{3,4}-?[0-9]{7,8}|[0-9]{8})", text
            ):
                raise MappingError("phone_invalid")
            if kind == "email":
                if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", text):
                    raise MappingError("email_invalid")
                text = text.lower()
            if kind == "bank" and not re.fullmatch(r"[0-9]{9,32}", text):
                raise MappingError("bank_invalid")
            if kind == "identity":
                text = _identity_card(text)
        return text
    if kind == "number":
        if isinstance(value, str) and transformed != "parse_number":
            raise MappingError("type_mismatch")
        if source is not None and source not in _NUMERIC and transformed != "parse_number":
            raise MappingError("type_mismatch")
        digits = prop.config.get("decimals")
        if digits is not None and type(digits) is not int:
            raise MappingError()
        return _json_number(_number(value), digits)
    if kind == "age":
        if type(value) is not int or not 0 <= value <= 130:
            raise MappingError("age_invalid")
        return value
    if kind in {"radio", "select", "checkbox", "gender", "ethnicity", "cascader"}:
        if source == "boolean" and transformed != "value_map":
            raise MappingError("type_mismatch")
        options = _options(prop)
        if kind == "cascader":
            if not isinstance(value, (list, tuple)) or not 1 <= len(value) <= 5:
                raise MappingError("option_not_found")
            result: list[object] = []
            for item in value:
                found = _match_option(item, options)
                result.append(found["value"])
                children = found.get("children", [])
                if not isinstance(children, list):
                    raise MappingError()
                options = children
            if options:
                raise MappingError("option_not_found")
            return result
        if kind == "checkbox" or kind == "select" and prop.config.get("multiple") is True:
            if not isinstance(value, (tuple, list)) or len(value) > 1000:
                raise MappingError("type_mismatch")
            selected = {_match_option(x, options)["value"] for x in value}
            return [x["value"] for x in options if x["value"] in selected]
        return _match_option(value, options)["value"]
    if kind in {"date", "birthday"}:
        return _date_value(value, prop, ctx)
    if kind in {"member", "department"}:
        return ctx.organization.resolve(_scalar_text(value), kind)
    if kind == "address":
        detail = ""
        if isinstance(value, dict):
            if not set(value) <= {"codes", "detail"}:
                raise MappingError("address_invalid")
            raw = value.get("codes")
            detail_value = value.get("detail")
            detail = "" if detail_value is None else _scalar_text(detail_value)
        else:
            raw = value
        if isinstance(raw, str):
            raw = raw.split("/")
        scope = prop.config.get("scope", 3)
        if (
            not isinstance(raw, (tuple, list))
            or len(raw) != scope
            or not all(isinstance(x, str) and re.fullmatch(r"[0-9]{6}", x) for x in raw)
        ):
            raise MappingError("address_invalid")
        cap = prop.config.get("detail_max_length", 200)
        if (
            not isinstance(cap, int)
            or len(detail) > cap
            or (detail and prop.config.get("detail") is False)
        ):
            raise MappingError("address_invalid")
        return {"codes": list(raw), "detail": detail}
    raise MappingError("mapping_invalid")


def _raw_field(field: FieldMapping, row: Mapping[str, object]) -> object:
    if field.has_constant:
        return field.constant
    col = field.column
    if isinstance(col, str):
        if col not in row:
            raise MappingError("source_column_missing")
        return row[col]
    if isinstance(col, tuple):
        if any(x not in row for x in col):
            raise MappingError("source_column_missing")
        return tuple(row[x] for x in col)
    if isinstance(col, Mapping):
        if any(x not in row for x in col.values()):
            raise MappingError("source_column_missing")
        return {k: row[x] for k, x in col.items()}
    raise MappingError()


def _source_type(field: FieldMapping, mapping: ValidatedMapping) -> str | None:
    return mapping.source_columns[field.column] if isinstance(field.column, str) else None


def _normalized_key(value: object) -> str:
    if isinstance(value, bool):
        normalized = "true" if value else "false"
    elif isinstance(value, (int, float, Decimal)):
        normalized = _canonical_number(_number(value))
    elif isinstance(value, str):
        normalized = value.strip()
    elif isinstance(value, (list, tuple)):
        normalized = "|".join(_normalized_key(x) for x in value)
    else:
        raise MappingError("identity_incomplete")
    if not normalized:
        raise MappingError("identity_incomplete")
    # Interoperability with documented record_key_value, not a security digest.
    if len(normalized.encode("utf-8")) > 800:
        normalized = "md5:" + hashlib.md5(normalized.encode(), usedforsecurity=False).hexdigest()
    return normalized


def identity_data(
    mapping: ValidatedMapping,
    row: Mapping[str, object],
    ctx: ConversionContext,
) -> tuple[dict[str, object], bytes]:
    data: dict[str, object] = {}
    keys: list[str] = []
    for part in mapping.spec.identity_parts:
        if part.column not in row or row[part.column] is None or row[part.column] == "":
            raise MappingError("identity_incomplete", property_key=part.property)
        try:
            value = convert_property(
                mapping.object.properties[part.property],
                row[part.column],
                mapping.source_columns[part.column],
                ctx,
            )
            keys.append(_normalized_key(value))
            data[part.property] = value
        except MappingError as exc:
            raise MappingError(exc.code, property_key=part.property) from exc
    return data, hashlib.sha256("\x1f".join(keys).encode()).digest()


def payload_data(
    mapping: ValidatedMapping,
    row: Mapping[str, object],
    identity: dict[str, object],
    ctx: ConversionContext,
) -> tuple[dict[str, object], bytes]:
    data = dict(identity)
    for item in mapping.spec.fields:
        try:
            raw = _raw_field(item, row)
            value = _apply_transform(raw, item.transform, row, ctx)
            data[item.property] = convert_property(
                mapping.object.properties[item.property],
                value,
                _source_type(item, mapping),
                ctx,
                transformed=item.transform.kind if item.transform else None,
            )
        except MappingError as exc:
            raise MappingError(exc.code, property_key=item.property) from exc
    try:
        serialized = json.dumps(
            data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError) as exc:
        raise MappingError("type_mismatch") from exc
    return data, hashlib.sha256(serialized.encode()).digest()
