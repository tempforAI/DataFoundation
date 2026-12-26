from __future__ import annotations

from typing import Any

from datafoundation.ai.catalog_rules import (
    Column,
    catalog_candidate,
    classify,
    merge,
    merge_catalog,
)
from datafoundation.ai.master_candidates import MASTER_SCHEMA, master_candidates, rank_master
from datafoundation.ai.schema import check_schema, validate


def test_local_samples_checksum_and_rule_priority() -> None:
    # Synthetic checksum fixture constructed from arbitrary ASCII digits.
    first = "00000000000000000"
    digits = "10X98765432"
    card = (
        first
        + digits[
            sum(
                int(c) * w
                for c, w in zip(
                    first, (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2), strict=True
                )
            )
            % 11
        ]
    )
    id_rule = classify(Column("field", "VARCHAR"), (card,) * 8 + ("invalid",) * 2)
    assert id_rule.semantic_type == "id_card" and id_rule.sensitivity == "secret"
    bank = classify(Column("account_card", "VARCHAR"), ("4111111111111111",) * 20)
    assert bank.semantic_type == "bank" and bank.sensitivity == "secret"
    assert (
        classify(Column("unrelated", "VARCHAR"), ("4111111111111111",) * 20).semantic_type != "bank"
    )
    phone = classify(Column("x", "VARCHAR"), ("13800000000",) * 8 + ("none",) * 2)
    assert phone.semantic_type == "phone" and phone.sensitivity == "masked"
    email = classify(Column("field", "VARCHAR"), ("fixture@example.invalid",) * 9)
    assert email.semantic_type == "email" and email.sensitivity == "masked"
    cred = classify(Column("api_key", "VARCHAR"))
    assert cred.sensitivity == "secret" and cred.suspected_credential
    assert classify(Column("amount", "DECIMAL(18,2)")).semantic_type == "money"
    assert classify(Column("address", "VARCHAR")).semantic_type == "place"
    assert classify(Column("count", "BIGINT")).semantic_type == "quantity"
    assert classify(Column("stamp", "TIMESTAMP")).semantic_type == "time"
    assert classify(Column("flag", "BOOLEAN")).semantic_type == "category"
    assert classify(Column("phone", "VARCHAR")).sensitivity == "masked"
    assert classify(Column("id_card", "VARCHAR")).sensitivity == "secret"
    assert classify(Column("bank_account", "VARCHAR")).sensitivity == "secret"
    assert classify(Column("note", "VARCHAR", "", sensitivity="unknown")).sensitivity == "secret"


def test_model_only_raises_and_cannot_change_real_column_identities() -> None:
    phone = Column("phone", "VARCHAR")
    rule = classify(phone, ("13800000000",) * 10)
    assert (
        merge(
            phone, rule, {"semantic_type": "text", "sensitivity": "public", "label": "手机"}
        ).sensitivity
        == "masked"
    )
    assert (
        merge(
            phone, rule, {"semantic_type": "text", "sensitivity": "public", "label": "手机"}
        ).semantic_type
        == "phone"
    )
    assert merge(phone, rule, {"sensitivity": "secret"}).sensitivity == "secret"
    amount = Column("units", "INTEGER")
    fallback = classify(amount)
    assert (
        merge(amount, fallback, {"semantic_type": "phone", "sensitivity": "public"}).semantic_type
        == "quantity"
    )
    assert merge(amount, fallback, {"semantic_type": "money"}).semantic_type == "money"
    text = Column("x", "VARCHAR")
    assert (
        merge(text, classify(text), {"semantic_type": "bank", "sensitivity": "public"}).sensitivity
        == "secret"
    )
    assert merge(text, classify(text), {"semantic_type": "email"}).sensitivity == "masked"
    assert merge(text, classify(text), {"label": "Bearer abcdefghijklmnopqrstuvwxyz"}).label == "x"
    cols = (phone, amount, text)
    natural = catalog_candidate("equipment", cols)
    assert natural["label"] == "设备" and len(natural["columns"]) == 3
    out = merge_catalog(
        "equipment",
        cols,
        {"phone": rule},
        {"dataset": "equipment", "columns": [{"name": "phone", "sensitivity": "public"}]},
    )
    assert [c["name"] for c in out] == ["phone", "units", "x"] and out[0]["sensitivity"] == "masked"
    for invalid in (
        {"dataset": "other", "columns": [{"name": "phone", "sensitivity": "public"}]},
        {"dataset": "equipment", "columns": [{"name": "unknown", "sensitivity": "public"}]},
        {
            "dataset": "equipment",
            "columns": [
                {"name": "phone", "sensitivity": "public"},
                {"name": "phone", "sensitivity": "secret"},
            ],
        },
    ):
        assert (
            merge_catalog("equipment", cols, {"phone": rule}, invalid)[0]["sensitivity"] == "masked"
        )


def test_master_candidate_ranking_identity_ambiguity_and_required() -> None:
    columns: list[dict[str, Any]] = [
        {"name": "equipment_code", "physical_type": "VARCHAR", "unique": True},
        {"name": "equipment_name", "physical_type": "VARCHAR"},
        {"name": "price", "physical_type": "DECIMAL(18,2)"},
        {"name": "password", "physical_type": "VARCHAR", "sensitivity": "secret"},
        {"name": "updated_at", "physical_type": "TIMESTAMP"},
    ]
    equipment = {
        "dataset": "src.equipment",
        "name": "equipment",
        "label": "设备",
        "columns": columns,
        "primary_key": ["equipment_code"],
        "row_estimate": 100,
        "fanin": 1,
        "recent_update_ratio": 0.1,
    }
    orders = {
        "dataset": "src.txn",
        "name": "txn",
        "columns": [{"name": "id", "physical_type": "BIGINT", "unique": True}],
        "primary_key": ["id"],
    }
    obj = {
        "key": "equipment",
        "label": "设备",
        "identity": ["equipment_code"],
        "properties": [
            {"key": "equipment_code", "label": "设备编码", "type": "text", "required": True},
            {"key": "equipment_name", "type": "name", "required": True},
            {"key": "price", "type": "number"},
            {"key": "password", "type": "text"},
            {"key": "status", "type": "select", "required": True},
        ],
    }
    check_schema(MASTER_SCHEMA)
    result = master_candidates({"datasets": [orders, equipment], "objects": [obj]})
    assert validate(result, MASTER_SCHEMA) == ()
    first = result["candidates"][0]
    assert first["dataset"] == "src.equipment" and first["score"] > rank_master(orders)[0]
    assert first["object"]["exists"] and first["identity"] == [
        {"property": "equipment_code", "column": "equipment_code"}
    ]
    assert "status" in first["unmapped_required"] and not first["option_maps"]
    assert not any(m["column"] == "password" for m in first["mappings"])
    assert result["candidates"][1]["object"]["exists"] is False
    bad = {
        **equipment,
        "primary_key": [],
        "columns": [{k: v for k, v in c.items() if k != "unique"} for c in columns],
    }
    assert master_candidates({"datasets": [bad], "objects": [obj]}) == {"candidates": []}


def test_metadata_types_are_only_proposed_when_mapping_is_supported() -> None:
    dataset = {
        "dataset": "src.records",
        "name": "records",
        "primary_key": ["id"],
        "columns": [
            {"name": "id", "physical_type": "BIGINT", "unique": True},
            {"name": "label", "physical_type": "VARCHAR"},
            {"name": "date", "physical_type": "TIMESTAMP"},
            {"name": "flag", "physical_type": "BOOLEAN"},
            {"name": "raw", "physical_type": "BLOB"},
            {"name": "json", "physical_type": "JSON"},
            {"name": "clock", "physical_type": "TIME"},
            {"name": "unproven"},
        ],
    }
    proposal = master_candidates({"datasets": [dataset], "objects": []})
    assert validate(proposal, MASTER_SCHEMA) == ()
    fields = proposal["candidates"][0]["object"]["suggested_properties"]
    assert {f["column"]: f["type"] for f in fields} == {
        "id": "number",
        "label": "text",
        "date": "date",
    }
    for unsupported in ("select", "member", "department", "phone"):
        candidate = master_candidates({"datasets": [dataset], "objects": []})
        candidate["candidates"][0]["object"]["suggested_properties"][0]["type"] = unsupported
        assert validate(candidate, MASTER_SCHEMA)
    incompatible = {
        "dataset": "src.bad",
        "name": "bad",
        "primary_key": ["unknown"],
        "columns": [{"name": "unknown", "physical_type": "BLOB", "unique": True}],
    }
    assert master_candidates({"datasets": [incompatible], "objects": []}) == {"candidates": []}
