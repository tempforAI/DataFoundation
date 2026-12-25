from collections.abc import Iterator, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import NAMESPACE_OID, uuid4, uuid5

import pytest

from datafoundation.connect.master_sync.conversion import (
    ConversionContext,
    OrgResolver,
    convert_property,
    identity_data,
    payload_data,
)
from datafoundation.connect.master_sync.execution import (
    ItemOutcome,
    UpstreamError,
    execute_plan,
    parse_outcomes,
)
from datafoundation.connect.master_sync.mapping import (
    DeletePolicy,
    FieldMapping,
    IdentityPart,
    MappingError,
    MappingSpec,
    Property,
    Transform,
    authorize_mapping,
    parse_ontology,
    validate_mapping,
)
from datafoundation.connect.master_sync.planner import KnownState, PreparedRow, batches, build_plan
from datafoundation.policy.decision import ColumnSpec, DatasetSpec, Grant, PolicyPrincipal

T, U, D, M = [uuid4() for _ in range(4)]
NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
CTX = ConversionContext(NOW, "Asia/Shanghai", "Asia/Shanghai")
DS = DatasetSpec(
    T,
    D,
    "raw",
    "assets",
    "lake",
    (
        ColumnSpec(uuid4(), "code", "code", "VARCHAR", "public"),
        ColumnSpec(uuid4(), "name", "name", "VARCHAR", "public"),
        ColumnSpec(uuid4(), "price", "price", "VARCHAR", "internal"),
        ColumnSpec(uuid4(), "state", "state", "BOOLEAN", "public"),
        ColumnSpec(uuid4(), "when_at", "when_at", "TIMESTAMP", "internal"),
    ),
)
DOC = {
    "format": 1,
    "object_types": [
        {
            "key": "item",
            "semantics": {"identity": ["code"]},
            "properties": [
                {"key": "code", "type": "text", "unique": True},
                {"key": "name", "type": "text"},
                {"key": "price", "type": "number", "decimals": 2},
                {
                    "key": "state",
                    "type": "select",
                    "options": [{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}],
                },
                {"key": "when", "type": "date", "date_type": "datetime"},
                {"key": "computed", "type": "formula"},
                {"key": "location", "type": "location"},
            ],
        }
    ],
}
OBJ = parse_ontology(DOC, "item")
SPEC = MappingSpec(
    T,
    M,
    "assets",
    "资产",
    D,
    "item",
    "identity",
    (IdentityPart("code", "code"),),
    (FieldMapping("name", "name"),),
    U,
    enabled=True,
)
VM = validate_mapping(SPEC, DS, OBJ)


def test_mapping_contract_and_owner_authorization() -> None:
    assert VM.match == "$identity"
    assert VM.required_column_ids == {DS.columns[0].id, DS.columns[1].id}
    for invalid in (
        replace(SPEC, identity_parts=()),
        replace(SPEC, fields=(FieldMapping("computed", "name"),)),
        replace(SPEC, fields=(FieldMapping("location", "name"),)),
        replace(SPEC, fields=(FieldMapping("state", "state"),)),
        replace(SPEC, fields=(FieldMapping("state", "state", transform=Transform("trim")),)),
        replace(SPEC, fields=(FieldMapping("name", "missing"),)),
        replace(SPEC, fields=(FieldMapping("name", "name"), FieldMapping("name", "code"))),
        replace(SPEC, filter_sql="name='x'"),
        replace(SPEC, delete_policy=DeletePolicy("mark", "state", "no")),
    ):
        with pytest.raises(MappingError):
            validate_mapping(invalid, DS, OBJ)
    assert validate_mapping(replace(SPEC, identity_mode="unique_property"), DS, OBJ).match == "code"
    owner = PolicyPrincipal(T, "member", "web", U, account_role="owner")
    authorize_mapping(VM, DS, owner, frozenset({"df.master_sync.manage"}), (), NOW)
    member = replace(owner, account_role="member")
    g = Grant(T, uuid4(), "member", str(U), "dataset", str(D), frozenset({"query"}))
    authorize_mapping(VM, DS, member, frozenset({"df.master_sync.manage"}), (g,), NOW)
    with pytest.raises(MappingError, match="permission_denied"):
        authorize_mapping(VM, DS, member, frozenset({"df.master_sync.manage"}), (), NOW)
    with pytest.raises(MappingError, match="permission_denied"):
        authorize_mapping(
            VM,
            DS,
            member,
            frozenset({"df.master_sync.manage"}),
            (replace(g, row_filter={"col": str(DS.columns[0].id), "op": "eq", "value": "x"}),),
            NOW,
        )
    with pytest.raises(MappingError):
        parse_ontology({"format": 1, "object_types": []}, "item")


def test_conversion_and_identity() -> None:
    typed = validate_mapping(
        replace(
            SPEC,
            fields=(
                FieldMapping("price", "price", transform=Transform("parse_number")),
                FieldMapping(
                    "state",
                    "state",
                    transform=Transform("value_map", {"map": {"true": "Yes", "false": "no"}}),
                ),
                FieldMapping("when", "when_at"),
            ),
        ),
        DS,
        OBJ,
    )
    row = {
        "code": "  EQ-1  ",
        "price": "1.235",
        "state": True,
        "when_at": datetime(2026, 12, 24, 12),
    }
    key, h = identity_data(typed, row, CTX)
    data, payload = payload_data(typed, row, key, CTX)
    assert data == {
        "code": "EQ-1",
        "price": 1.24,
        "state": "yes",
        "when": "2026-12-24T12:00:00+08:00",
    }
    assert len(h) == len(payload) == 32
    assert identity_data(typed, row | {"code": "EQ-1"}, CTX)[1] == h
    bad = validate_mapping(replace(SPEC, fields=(FieldMapping("price", "price"),)), DS, OBJ)
    with pytest.raises(MappingError, match="type_mismatch"):
        payload_data(bad, row, key, CTX)
    valid_card = "11010519491231002X"
    assert convert_property(Property("citizen", "identity"), valid_card.lower(), "string", CTX) == (
        valid_card
    )
    with pytest.raises(MappingError, match="identity_invalid"):
        convert_property(Property("citizen", "identity"), valid_card[:-1] + "1", "string", CTX)
    assert convert_property(Property("mail", "email"), " A@B.COM ", "string", CTX) == "a@b.com"
    assert convert_property(Property("number", "number"), Decimal("1.50"), "number", CTX) == 1.5
    with pytest.raises(MappingError):
        convert_property(Property("number", "number"), "1.5", "string", CTX)
    assert convert_property(Property("age", "age"), 130, "integer", CTX) == 130
    assert (
        convert_property(Property("b", "birthday"), date(2020, 1, 1), "date", CTX) == "2020-01-01"
    )
    options = Property(
        "state",
        "select",
        {"options": [{"value": "yes", "label": "Y"}, {"value": "no", "label": "yes"}]},
    )
    assert convert_property(options, "yes", "string", CTX) == "yes"  # value precedes label
    multi = Property(
        "status",
        "checkbox",
        {"options": [{"value": "a", "label": "A"}, {"value": "b", "label": "B"}]},
    )
    assert convert_property(multi, ["B", "A", "B"], "array", CTX) == ["a", "b"]
    member = uuid4()
    ctx = replace(CTX, organization=OrgResolver({"x@y.test": (member,)}, {}))
    assert convert_property(Property("keeper", "member"), "X@Y.TEST", "string", ctx) == str(member)
    with pytest.raises(MappingError):
        convert_property(Property("keeper", "member"), "other@y.test", "string", ctx)


def test_complete_plan_duplicates_missing_and_unchanged() -> None:
    rows: list[dict[str, object]] = [
        {"code": " x ", "name": "X"},
        {"code": "x", "name": "Other"},
        {"code": "y", "name": "Y"},
        {"code": None, "name": "Z"},
    ]
    previous = identity_data(VM, {"code": "gone"}, CTX)[1]
    plan = build_plan(VM, rows, CTX, {previous: KnownState(bytes(32))})
    assert plan.source_rows == 4 and plan.invalid_rows == 1 and plan.duplicate_rows == 2
    assert len(plan.rows) == 1 and plan.rows[0].data["code"] == "y"
    assert plan.missing_in_source == 1 and not plan.identity_complete and not plan.missing_digests
    known = {plan.rows[0].identity_digest: KnownState(plan.rows[0].payload_digest)}
    assert build_plan(VM, rows, CTX, known).unchanged_skipped == 1
    assert len(build_plan(VM, rows, CTX, known, full=True).rows) == 1
    assert build_plan(VM, rows[:3], CTX, {previous: KnownState(bytes(32))}).missing_digests == (
        previous,
    )
    with pytest.raises(MappingError, match="source_too_large"):
        build_plan(VM, rows, CTX, {}, row_limit=2)
    with pytest.raises(MappingError, match="source_too_large"):
        build_plan(VM, rows, CTX, {}, byte_limit=1)

    def short_reader() -> Iterator[Mapping[str, object]]:
        yield rows[0]
        raise RuntimeError("source read failed")

    with pytest.raises(RuntimeError):
        build_plan(VM, short_reader(), CTX, {})


@pytest.mark.asyncio
async def test_five_batches_retry_resume_and_no_duplicate_creation() -> None:
    rows = [{"code": f"key-{i}", "name": f"Name-{i}"} for i in range(2345)]
    plan = build_plan(VM, rows, CTX, {})
    assert [len(x) for x in batches(plan, VM.match, 500)] == [500, 500, 500, 500, 345]
    state: dict[bytes, KnownState] = {}
    remote: set[bytes] = set()
    calls = 0
    slept: list[float] = []
    checkpoints: list[bytes] = []
    crashed = False

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    async def send(key: str, match: str, batch: tuple[PreparedRow, ...]) -> Mapping[str, object]:
        nonlocal calls, crashed
        assert key == "item" and match == "$identity"
        calls += 1
        if calls == 3:
            raise UpstreamError(500, "server_error")
        if calls == 4:
            raise UpstreamError(429, "rate_limited", 30)
        if len(checkpoints) == 3 and not crashed:
            crashed = True
            raise RuntimeError("synthetic worker exit before fourth batch")
        results = []
        summary = {"created": 0, "updated": 0, "unchanged": 0, "failed": 0}
        for idx, row in enumerate(batch):
            status = "unchanged" if row.identity_digest in remote else "created"
            remote.add(row.identity_digest)
            summary[status] += 1
            results.append(
                {
                    "index": idx,
                    "status": status,
                    "id": str(uuid5(NAMESPACE_OID, row.identity_digest.hex())),
                    "version": 1,
                }
            )
        return {"summary": summary, "results": results}

    async def commit(
        batch: tuple[PreparedRow, ...], results: tuple[ItemOutcome, ...], checkpoint: bytes
    ) -> None:
        assert len(batch) == len(results)
        for row in batch:
            state[row.identity_digest] = KnownState(row.payload_digest)
        checkpoints.append(checkpoint)

    with pytest.raises(RuntimeError):
        await execute_plan(VM, plan, send, commit, sleep=sleep)
    assert len(remote) == 1500 and len(checkpoints) == 3
    assert slept == [1, 30]
    resumed = build_plan(VM, reversed(rows), CTX, state)
    assert resumed.fingerprint == plan.fingerprint
    await execute_plan(
        VM,
        resumed,
        send,
        commit,
        checkpoint=checkpoints[-1],
        stored_fingerprint=plan.fingerprint,
        sleep=sleep,
    )
    assert len(remote) == 2345 and len(checkpoints) == 5
    assert build_plan(VM, rows, CTX, state).unchanged_skipped == 2345
    assert len(build_plan(VM, rows, CTX, state, full=True).rows) == 2345
    with pytest.raises(MappingError, match="source_snapshot_changed"):
        await execute_plan(
            VM,
            build_plan(VM, rows[:-1], CTX, state),
            send,
            commit,
            checkpoint=checkpoints[-1],
            stored_fingerprint=plan.fingerprint,
        )


@pytest.mark.asyncio
async def test_permission_failure_stops_and_invalid_response_rejected() -> None:
    plan = build_plan(VM, [{"code": "a", "name": "A"}], CTX, {})
    committed: list[ItemOutcome] = []

    async def send(_key: str, _match: str, _batch: tuple[PreparedRow, ...]) -> Mapping[str, object]:
        return {
            "summary": {"created": 0, "updated": 0, "unchanged": 0, "failed": 1},
            "results": [
                {
                    "index": 0,
                    "status": "failed",
                    "error": {"code": "field_forbidden", "message": "private-value"},
                }
            ],
        }

    async def commit(
        _batch: tuple[PreparedRow, ...], results: tuple[ItemOutcome, ...], _checkpoint: bytes
    ) -> None:
        committed.extend(results)

    with pytest.raises(UpstreamError, match="permission_denied"):
        await execute_plan(VM, plan, send, commit)
    assert len(committed) == 1 and "private-value" not in str(committed)
    with pytest.raises(UpstreamError):
        parse_outcomes({"summary": {}, "results": [{"index": 1, "status": "failed"}]}, 1)


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"summary": {}, "results": [None]},
        {"summary": {}, "results": [{"index": 0, "status": "failed"}]},
        {
            "summary": {},
            "results": [{"index": 0, "status": "failed", "error": {"code": "bad path"}}],
        },
        {"summary": {}, "results": [{"index": 0, "status": "created", "id": "not-a-uuid"}]},
        {"summary": {}, "results": [{"index": 0, "status": "created", "id": str(U), "version": 0}]},
        {"summary": {}, "results": [{"index": 0, "status": "created", "id": str(U), "version": 1}]},
    ],
)
def test_upstream_shape(raw: Mapping[str, object]) -> None:
    with pytest.raises(UpstreamError, match="invalid_upstream_response"):
        parse_outcomes(raw, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,after,expected_calls",
    [(403, None, 1), (429, float("nan"), 1), (500, None, 4), (None, None, 4)],
)
async def test_retry_bounds(status: int | None, after: float | None, expected_calls: int) -> None:
    plan = build_plan(VM, [{"code": "a", "name": "A"}], CTX, {})
    calls = 0
    sleeps: list[float] = []

    async def send(_key: str, _match: str, _batch: tuple[PreparedRow, ...]) -> Mapping[str, object]:
        nonlocal calls
        calls += 1
        if status is None:
            raise TimeoutError
        raise UpstreamError(status, "retry", after)

    async def commit(
        _batch: tuple[PreparedRow, ...], _outcomes: tuple[ItemOutcome, ...], _checkpoint: bytes
    ) -> None:
        raise AssertionError("must not advance checkpoint")

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    with pytest.raises(UpstreamError):
        await execute_plan(VM, plan, send, commit, sleep=sleep)
    assert calls == expected_calls
    assert sleeps == ([1, 5, 30] if expected_calls == 4 else [])
    with pytest.raises(MappingError, match="mapping_disabled"):
        await execute_plan(
            replace(VM, spec=replace(VM.spec, enabled=False)), plan, send, commit, sleep=sleep
        )


@pytest.mark.asyncio
async def test_mark_executor_blocks_before_any_outbound_effect() -> None:
    mapping = replace(VM, spec=replace(VM.spec, delete_policy=DeletePolicy("mark", "name", "x")))
    plan = build_plan(mapping, [{"code": "a", "name": "A"}], CTX, {})

    async def send(
        _object: str, _match: str, _batch: tuple[PreparedRow, ...]
    ) -> Mapping[str, object]:
        raise AssertionError("mark execution must not call upstream")

    async def commit(
        _batch: tuple[PreparedRow, ...], _results: tuple[ItemOutcome, ...], _checkpoint: bytes
    ) -> None:
        raise AssertionError("mark execution must not commit")

    with pytest.raises(MappingError, match="delete_mark_requires_existing_only_upsert"):
        await execute_plan(mapping, plan, send, commit)


@pytest.mark.asyncio
async def test_strict_same_binding_retry_then_terminal_unknown_if_guard_lost() -> None:
    plan = build_plan(VM, [{"code": "a", "name": "A"}], CTX, {})
    attempts: list[tuple[PreparedRow, ...]] = []
    sleeps: list[float] = []
    calls = 0
    committed: list[ItemOutcome] = []

    async def send(_key: str, _match: str, batch: tuple[PreparedRow, ...]) -> Mapping[str, object]:
        nonlocal calls
        calls += 1
        attempts.append(batch)
        if calls == 1:
            raise UpstreamError(None, "transport_failure")
        raise UpstreamError(403, "permission_denied")

    async def commit(
        _batch: tuple[PreparedRow, ...], outcomes: tuple[ItemOutcome, ...], _checkpoint: bytes
    ) -> None:
        committed.extend(outcomes)

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    with pytest.raises(UpstreamError, match="master_write_outcome_unknown"):
        await execute_plan(VM, plan, send, commit, sleep=sleep, strict_binding=True)
    assert calls == 2 and attempts[0] == attempts[1] and sleeps == [1] and not committed

    async def good(_key: str, _match: str, batch: tuple[PreparedRow, ...]) -> Mapping[str, object]:
        attempts.append(batch)
        if len(attempts) == 1:
            raise UpstreamError(500, "server_error")
        return {
            "summary": {"created": 0, "updated": 0, "unchanged": 1, "failed": 0},
            "results": [{"index": 0, "status": "unchanged", "id": str(U), "version": 1}],
        }

    attempts.clear()
    sleeps.clear()
    await execute_plan(VM, plan, good, commit, sleep=sleep, strict_binding=True)
    assert attempts[0] == attempts[1] and sleeps == [1]
    assert len(committed) == 1 and committed[0].status == "unchanged"
