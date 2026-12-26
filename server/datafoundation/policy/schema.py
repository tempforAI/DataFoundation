"""Save-time filter validation independent from actor's current attribute values.

Ontology shape derives only from public integration contract 04 §4.9.1, §4.5.3.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from uuid import UUID

from datafoundation.policy.decision import (
    DatasetSpec,
    Grant,
    PolicyError,
    PolicyPrincipal,
    VisibleSet,
)
from datafoundation.policy.filters import FilterCompiler

_SAMPLE: dict[str, object] = {"string": "x", "number": 1, "date": "2026-01-01", "boolean": True}
_DUMMY = UUID(int=1)


def ontology_shapes(document: object) -> dict[tuple[str, str], int]:
    if document is None:
        return {}
    if (
        not isinstance(document, dict)
        or document.get("format") != 1
        or not isinstance(document.get("object_types"), list)
    ):
        raise PolicyError("invalid ontology snapshot")
    result: dict[tuple[str, str], int] = {}
    for obj in document["object_types"]:
        if not isinstance(obj, dict) or not isinstance(obj.get("key"), str):
            raise PolicyError("invalid ontology snapshot")
        key = obj["key"]
        if (key, "record_id") in result or obj.get("status") == "archived":
            raise PolicyError("invalid ontology snapshot")
        result[key, "record_id"] = 1
        semantics = obj.get("semantics")
        if not isinstance(semantics, dict):
            raise PolicyError("invalid ontology snapshot")
        identity = semantics.get("identity")
        if semantics.get("identity_suspended") is True or identity in (None, []):
            continue
        if (
            not isinstance(identity, list)
            or not 1 <= len(identity) <= 3
            or not all(isinstance(x, str) and x for x in identity)
            or len(set(identity)) != len(identity)
        ):
            raise PolicyError("invalid ontology identity")
        # The contract says the identity list references existing properties.
        # A cropped document can omit some, which makes an identity grant unsafe.
        properties = obj.get("properties")
        if not isinstance(properties, list):
            raise PolicyError("invalid ontology properties")
        keys = {p.get("key") for p in properties if isinstance(p, dict)}
        if not set(identity) <= keys:
            continue
        result[key, "identity"] = len(identity)
    return result


def validate_filter_schema(
    g: Grant,
    ds: DatasetSpec,
    principal: PolicyPrincipal,
    now: datetime,
    *,
    attributes: Mapping[str, tuple[str, bool]],
    ontology: Mapping[tuple[str, str], int],
) -> None:
    """Validate every branch even if the current actor has no attribute value."""
    if g.row_filter is None:
        return
    visible: dict[tuple[str, str], VisibleSet] = {}
    attrs: dict[str, object] = {}
    active = {str(c.id) for c in ds.columns if not c.removed and not c.is_system}
    count = 0

    def visit(node: object, depth: int) -> None:
        nonlocal count
        count += 1
        if depth > 6 or count > 50 or not isinstance(node, dict):
            raise PolicyError("too_complex or malformed filter")
        if set(node) in ({"all"}, {"any"}):
            value = next(iter(node.values()))
            if not isinstance(value, list) or not 1 <= len(value) <= 20:
                raise PolicyError("invalid filter group")
            for child in value:
                visit(child, depth + 1)
        elif set(node) == {"not"}:
            visit(node["not"], depth + 1)
        elif set(node) == {"inherit_object"}:
            if g.subject_type == "app":
                raise PolicyError("var_not_applicable")
            spec = node["inherit_object"]
            if not isinstance(spec, dict):
                raise PolicyError("inherit_invalid")
            key, match, cols = spec.get("object"), spec.get("match"), spec.get("columns")
            if (
                not isinstance(key, str)
                or not isinstance(match, str)
                or not isinstance(cols, list)
                or not all(isinstance(c, str) for c in cols)
                or (key, match) not in ontology
                or len(cols) != ontology[key, match]
                or not set(cols) <= active
            ):
                raise PolicyError("inherit_invalid")
            visible[key, match] = VisibleSet(True, ())
        else:
            if not isinstance(node.get("col"), str) or node["col"] not in active:
                raise PolicyError("unknown_column")
            value = node.get("value")
            if isinstance(value, dict) and set(value) == {"var"}:
                if g.subject_type == "app":
                    raise PolicyError("var_not_applicable")
                name = value["var"]
                if not isinstance(name, str):
                    raise PolicyError("unknown_var")
                if name.startswith("$user.attr."):
                    attr = name.removeprefix("$user.attr.")
                    if attr not in attributes:
                        raise PolicyError("unknown_var")
                    typ, multi = attributes[attr]
                    if typ not in _SAMPLE:
                        raise PolicyError("type_mismatch")
                    attrs[attr] = (_SAMPLE[typ],) if multi else _SAMPLE[typ]
                elif name not in {
                    "$user.id",
                    "$user.department",
                    "$user.department_tree",
                    "$user.roles",
                }:
                    raise PolicyError("unknown_var")

    visit(g.row_filter, 1)
    # Dummy values authorize no real actor and never reach the executable plan.
    dummy = replace(
        principal,
        kind="member",
        user_id=_DUMMY,
        app_id=None,
        department_id=_DUMMY,
        department_tree=frozenset({_DUMMY}),
        roles=frozenset({"member"}),
        attrs=attrs,
    )
    FilterCompiler(dummy, ds, now, visible).compile(g.row_filter)
