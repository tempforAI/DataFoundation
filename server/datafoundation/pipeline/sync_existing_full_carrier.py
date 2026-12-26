"""Private one-use provenance of a real reserved existing-full EOF read.

This is an in-process identity fence, not current authorization, a native
close receipt, a durable start, a recovery token or a writer. Only the actual
trusted reader issues after its owned native/source context returned and its
final fresh check succeeded. Python-private state is not a security
boundary against already privileged in-process code. Public dataclass
construction/copying, a caller EOF boolean, or a claimed token cannot issue.

No row buffers, owner contexts, settings, connection pools or lease events
are retained by this registry. Live entries are bounded; consumed identity
tombstones survive until that exact result dies. Forked children cannot
claim inherited evidence.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from threading import RLock
from typing import TYPE_CHECKING
from weakref import ReferenceType, ref

from datafoundation.config import Role, Settings
from datafoundation.jobs.queue import Job
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.sync_admission import SyncAdmissionInvalid
from datafoundation.pipeline.sync_existing_full_admission import ExistingFullAdmission
from datafoundation.store import Database

if TYPE_CHECKING:
    from .sync_existing_full_reader import ExistingFullInput, _Collected


_PID = os.getpid()
_MAX_LIVE = 32
_LOCK = RLock()


@dataclass(repr=False)
class _IssuedSource:
    source: ReferenceType[ExistingFullInput] = field(repr=False)
    context: ReferenceType[JobContext] = field(repr=False)
    settings: ReferenceType[Settings] = field(repr=False)
    db: ReferenceType[Database] = field(repr=False)
    job: ReferenceType[Job] = field(repr=False)
    lease: ReferenceType[asyncio.Event] = field(repr=False)
    admission: ReferenceType[ExistingFullAdmission] = field(repr=False)
    rows_identity: int
    retained_bytes: int
    consumed: bool = False


# Key by identity, NOT the dataclass structural equality/hash (the admission
# may contain an unhashable mapping, and equal copies are not evidence).
_ISSUED: dict[int, _IssuedSource] = {}


def _unavailable() -> SyncAdmissionInvalid:
    return SyncAdmissionInvalid("sync_existing_full_input_unissued")


def _owner_matches(ctx: JobContext, settings: Settings, admitted: ExistingFullAdmission) -> bool:
    return (
        type(ctx) is JobContext
        and type(settings) is Settings
        and settings.role is Role.WORKER
        and settings.tier == 2
        and settings.deploy_mode == "single"
        and type(admitted) is ExistingFullAdmission
        and ctx.job.kind == "sync_run"
        and ctx.job.tenant_id == admitted.tenant
        and ctx.job.id == admitted.job_id
        and ctx.job.target_id == admitted.sync_id
        and ctx.job.attempts == admitted.job_attempt
        and ctx.job.payload == {"run_id": str(admitted.run_id)}
    )


def _issue_after_reader_close(
    ctx: JobContext,
    settings: Settings,
    admitted: ExistingFullAdmission,
    collected: _Collected,
) -> ExistingFullInput:
    """Actual reader only, after context exit and final fresh admission check.

    The producer supplies its private native-collected value, never a
    constructible public ExistingFullInput or an EOF/closed boolean. This
    assertion is synchronous: no await between final verified read and
    entering the registry, or between issuance and returning the object.
    """
    from .sync_existing_full_reader import ExistingFullInput, _Collected

    if (
        os.getpid() != _PID
        or type(collected) is not _Collected
        or not _owner_matches(ctx, settings, admitted)
        or type(collected.rows) is not tuple
        or type(collected.retained_bytes) is not int
        or not 0 <= collected.retained_bytes <= 8 * 1024 * 1024
        or len(collected.rows) > min(10_000, admitted.plan.max_rows)
        or bool(collected.rows) != bool(collected.retained_bytes)
    ):
        raise _unavailable()
    ctx.ensure_lease()
    result = ExistingFullInput(admitted, collected.rows, collected.retained_bytes)
    key = id(result)

    def expire(reference: ReferenceType[ExistingFullInput]) -> None:
        # Don't acquire a lock possibly inherited in a fork. Verify the
        # exact weak-reference object so delayed callbacks cannot remove a
        # later result assigned the same numeric object address.
        if os.getpid() != _PID:
            return
        with _LOCK:
            entry = _ISSUED.get(key)
            if entry is not None and entry.source is reference:
                del _ISSUED[key]

    with _LOCK:
        ctx.ensure_lease()
        # The trusted native collector is single-use, even within this
        # private producer; its collected object is never accepted by claim.
        if collected._issued.is_set() or key in _ISSUED or len(_ISSUED) >= _MAX_LIVE:
            raise _unavailable()
        entry = _IssuedSource(
            ref(result, expire),
            ref(ctx),
            ref(settings),
            ref(ctx.db),
            ref(ctx.job),
            ref(ctx.lease_lost),
            ref(admitted),
            id(result.rows),
            result.retained_bytes,
        )
        collected._mark_issued()
        _ISSUED[key] = entry
    return result


def _claim_existing_full_input(
    ctx: JobContext, settings: Settings, source: ExistingFullInput
) -> ExistingFullInput:
    """Consume the exact previously issued object once, before any await.

    A foreign context/settings object cannot consume or use the rightful
    owner's evidence. A matched owner's stale lease/context fails closed
    and still consumes it. A future orchestration must independently
    revalidate actual admission, physical target, raw lock and budget;
    this function authorizes none of those operations.
    """
    from .sync_existing_full_reader import ExistingFullInput

    if (
        os.getpid() != _PID
        or type(ctx) is not JobContext
        or type(settings) is not Settings
        or type(source) is not ExistingFullInput
    ):
        raise _unavailable()
    with _LOCK:
        entry = _ISSUED.get(id(source))
        if (
            entry is None
            or entry.consumed
            or entry.source() is not source
            or entry.context() is not ctx
            or entry.settings() is not settings
        ):
            raise _unavailable()
        # Consume before any subsequent authority test or future I/O.
        entry.consumed = True
        if (
            entry.db() is not ctx.db
            or entry.job() is not ctx.job
            or entry.lease() is not ctx.lease_lost
            or entry.admission() is not source.admission
            or entry.rows_identity != id(source.rows)
            or entry.retained_bytes != source.retained_bytes
            or not _owner_matches(ctx, settings, source.admission)
        ):
            raise _unavailable()
        ctx.ensure_lease()
    return source
