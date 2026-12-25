"""Reserved refresh intents for trusted, already persisted tenant inbox rows.

No external event parsing/signature, replay, receipt, database, cache mutation,
network, queue enqueue or status write. Actual worker lease, verified tenant
state, durable object-epoch debounce and completion checks are later work.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

_KEY = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_RECORD = frozenset({"record.created", "record.updated", "record.deleted"})


class RefreshInvalid(ValueError):
    def __init__(self) -> None:
        super().__init__("event_refresh_unavailable")


@dataclass(frozen=True)
class InboxSignal:
    """Projected by a later authorized DB reader, not a request DTO."""

    tenant: UUID
    event_id: UUID
    seq: int
    kind: str
    occurred_at: datetime
    version: int | None = None
    object_key: str | None = None


@dataclass(frozen=True)
class RefreshState:
    tenant: UUID
    authz_version: int
    ontology_seq: int
    enabled_mirrors: frozenset[str]
    inherited_objects: frozenset[str]


@dataclass(frozen=True)
class VersionIntent:
    target_version: int
    signals: tuple[UUID, ...]


@dataclass(frozen=True)
class ObjectIntent:
    object_key: str
    mirror_due: datetime | None
    invalidate_epoch: bool
    signals: tuple[UUID, ...]


@dataclass(frozen=True)
class RefreshPlan:
    org: VersionIntent | None
    ontology: VersionIntent | None
    # Keep ontology-induced scheduling separate from the record watermark;
    # an earlier ontology schedule must not silently consume a record signal.
    ontology_mirrors: tuple[str, ...]
    objects: tuple[ObjectIntent, ...]
    stale: tuple[UUID, ...]
    unknown: tuple[UUID, ...]
    not_watched: tuple[UUID, ...]


def _version(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**63


def _id(value: object) -> bool:
    return isinstance(value, UUID) and value.int != 0


def _clock(value: datetime) -> datetime:
    if type(value) is not datetime or value.utcoffset() is None:
        raise RefreshInvalid()
    try:
        return value.astimezone(UTC)
    except (ValueError, OverflowError):
        raise RefreshInvalid() from None


def plan_refresh(
    state: RefreshState, pending: tuple[InboxSignal, ...], *, now: datetime
) -> RefreshPlan:
    now = _clock(now)
    if (
        type(state) is not RefreshState
        or not _id(state.tenant)
        or not _version(state.authz_version)
        or not _version(state.ontology_seq)
        or type(state.enabled_mirrors) is not frozenset
        or type(state.inherited_objects) is not frozenset
        or len(state.enabled_mirrors | state.inherited_objects) > 1000
        or any(
            type(k) is not str or not _KEY.fullmatch(k)
            for k in state.enabled_mirrors | state.inherited_objects
        )
        or type(pending) is not tuple
        or len(pending) > 1000
    ):
        raise RefreshInvalid()

    seq = 0
    seen: set[UUID] = set()
    org: list[tuple[int, UUID]] = []
    ontology: list[tuple[int, UUID]] = []
    records: dict[str, list[tuple[datetime, UUID]]] = {}
    stale: list[UUID] = []
    unknown: list[UUID] = []
    unwatched: list[UUID] = []
    watched = state.enabled_mirrors | state.inherited_objects
    for signal in pending:
        if (
            type(signal) is not InboxSignal
            or signal.tenant != state.tenant
            or not _id(signal.event_id)
            or signal.event_id in seen
            or not _version(signal.seq)
            or signal.seq <= seq
            or type(signal.kind) is not str
            or not 1 <= len(signal.kind) <= 64
        ):
            raise RefreshInvalid()
        seq = signal.seq
        seen.add(signal.event_id)
        occurred = _clock(signal.occurred_at)
        if signal.kind in {"org.changed", "ontology.published"}:
            if (
                signal.object_key is not None
                or signal.version is None
                or not _version(signal.version)
            ):
                raise RefreshInvalid()
            target, local = (
                (org, state.authz_version)
                if signal.kind == "org.changed"
                else (ontology, state.ontology_seq)
            )
            if signal.version > local:
                target.append((signal.version, signal.event_id))
            else:
                stale.append(signal.event_id)
        elif signal.kind in _RECORD:
            key = signal.object_key
            if (
                type(key) is not str
                or not _KEY.fullmatch(key)
                or signal.version is None
                or not _version(signal.version)
            ):
                raise RefreshInvalid()
            if key not in watched:
                unwatched.append(signal.event_id)
            else:
                records.setdefault(key, []).append((occurred, signal.event_id))
        else:
            # Unknown persisted type is a no-op, not a data operation.
            unknown.append(signal.event_id)

    def version_intent(values: list[tuple[int, UUID]]) -> VersionIntent | None:
        if not values:
            return None
        return VersionIntent(max(v for v, _ in values), tuple(i for _, i in values))

    object_intents: list[ObjectIntent] = []
    for key, values in sorted(records.items()):
        due = None
        if key in state.enabled_mirrors:
            try:
                due = max(
                    now + timedelta(seconds=10), max(t for t, _ in values) + timedelta(seconds=65)
                )
            except OverflowError:
                raise RefreshInvalid() from None
        object_intents.append(
            ObjectIntent(
                key,
                due,
                key in state.inherited_objects,
                tuple(i for _, i in values),
            )
        )
    return RefreshPlan(
        version_intent(org),
        version_intent(ontology),
        tuple(sorted(state.enabled_mirrors)) if ontology else (),
        tuple(object_intents),
        tuple(stale),
        tuple(unknown),
        tuple(unwatched),
    )
