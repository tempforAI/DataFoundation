"""07 §9.3 fixed mask expressions, inserted only into trusted derived tables."""

from __future__ import annotations

from typing import cast

from sqlglot import exp, parse_one

from datafoundation.policy.decision import ColumnSpec, PolicyError

# Static templates, never interpolated with request data. The single placeholder
# is substituted as an AST, so registered identifiers cannot introduce SQL.
_X = "CAST(__value AS VARCHAR)"
_N = f"length({_X})"
_TEXT = (
    f"CASE WHEN {_X} IS NULL THEN NULL WHEN {_N} <= 2 THEN repeat('*', {_N}) "
    f"ELSE left({_X}, 1) || repeat('*', {_N} - 2) || right({_X}, 1) END"
)
_PHONE = (
    f"CASE WHEN {_X} IS NULL THEN NULL WHEN {_N} >= 8 THEN left({_X}, 3) "
    f"|| repeat('*', {_N} - 7) || right({_X}, 4) ELSE {_TEXT} END"
)
_U_N = f"({_N} - strpos(reverse({_X}), '@'))"
_U = f"substring({_X}, 1, {_U_N})"
_D = f"substring({_X}, {_U_N} + 1)"
_TEMPLATES = {
    "mask_text": _TEXT,
    "mask_phone": _PHONE,
    "mask_id": _PHONE,
    "mask_bank": (
        f"CASE WHEN {_X} IS NULL THEN NULL WHEN {_N} >= 8 THEN '****' || right({_X},4) "
        f"ELSE {_TEXT} END"
    ),
    "mask_name": (
        f"CASE WHEN {_X} IS NULL THEN NULL WHEN {_N} <= 1 THEN repeat('*', {_N}) "
        f"ELSE left({_X}, 1) || repeat('*', {_N}-1) END"
    ),
    "mask_address": (
        f"CASE WHEN {_X} IS NULL THEN NULL WHEN {_N} < 4 THEN repeat('*', {_N}) "
        f"ELSE left({_X}, least(6, {_N} // 2)) || '****' END"
    ),
    "mask_email": (
        f"CASE WHEN {_X} IS NULL THEN NULL WHEN strpos({_X}, '@')=0 THEN {_TEXT} "
        f"WHEN {_U_N}=0 THEN {_X} ELSE left({_U},1) || repeat('*',{_U_N}-1) || {_D} END"
    ),
    "mask_money_band": (
        "CASE WHEN __value IS NULL THEN NULL WHEN __value < 0 THEN '<0' "
        "WHEN __value < 1000 THEN '0–1千' WHEN __value < 10000 THEN '1千–1万' "
        "WHEN __value < 100000 THEN '1万–10万' WHEN __value < 1000000 THEN '10万–100万' "
        "WHEN __value < 10000000 THEN '100万–1000万' ELSE '≥1000万' END"
    ),
    "mask_year": "strftime(CAST(__value AS TIMESTAMP), '%Y')",
    "mask_null": "CAST(NULL AS VARCHAR)",
}
_DEFAULT = {
    "phone": "mask_phone",
    "email": "mask_email",
    "id_card": "mask_id",
    "bank": "mask_bank",
    "name": "mask_name",
    "place": "mask_address",
    "money": "mask_money_band",
    "time": "mask_year",
    "file": "mask_null",
}
_PROGRAMS = {k: parse_one(v, read="duckdb") for k, v in _TEMPLATES.items()}


def default_mask(engine_type: str, semantic_type: str | None = None) -> str:
    """Unsupported complex/boolean values are never converted to partial text."""
    t = engine_type.upper()
    if (
        t == "BOOLEAN"
        or t in {"BLOB", "JSON"}
        or t.endswith("[]")
        or t.startswith(("LIST", "STRUCT", "MAP", "ARRAY", "UNION"))
    ):
        return "mask_null"
    return _DEFAULT.get(semantic_type or "", "mask_text")


def mask_expression(
    column: ColumnSpec,
    *,
    semantic_type: str | None = None,
) -> exp.Expression:
    """Return a new expression referencing only the trusted __src alias."""
    name = column.mask_fn or default_mask(column.engine_type, semantic_type or column.semantic_type)
    template = _PROGRAMS.get(name)
    if template is None:
        raise PolicyError("unknown mask function")
    ref = exp.column(column.physical, table="__src", quoted=True)

    def substitute(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.Column) and node.name == "__value":
            return ref.copy()
        return node

    return cast(exp.Expression, template.transform(substitute))
