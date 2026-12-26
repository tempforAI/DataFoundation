"""Pure refusal/state shapes only; never issue a fake actual EOF carrier."""

from copy import copy
from dataclasses import replace
from typing import cast
from uuid import uuid4

import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Settings, load_settings
from datafoundation.jobs.queue import Job
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.sync_admission import SyncAdmissionInvalid
from datafoundation.pipeline.sync_existing_full_admission import (
    ExistingFullAdmission,
    HistoricalInitialPublication,
)
from datafoundation.pipeline.sync_existing_full_carrier import (
    _claim_existing_full_input,
    _issue_after_reader_close,
)
from datafoundation.pipeline.sync_existing_full_reader import ExistingFullInput, _Collected
from datafoundation.store import Database
from tests.store.test_raw_initial_writer_lifecycle import _plan
from tests.support.env import base_env


def _unissued_shape() -> tuple[JobContext, Settings, ExistingFullInput]:
    _, start = _plan()
    a = start.admission
    job = Job(
        a.job_id,
        a.tenant,
        "sync_run",
        a.sync_id,
        {"run_id": str(a.run_id)},
        a.job_attempt,
        4,
        "fixture",
    )
    ctx = JobContext(cast(Database, object()), job, SYSTEM_CLOCK)
    settings = load_settings(base_env(DF_TIER="2"), Role.WORKER, phase=2)
    history = HistoricalInitialPublication(
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        start.target_dataset_id,
        1,
        2,
        uuid4(),
        1,
        a.sync_updated_at,
        1,
        1,
        128,
        "0" * 64,
        a.sync_updated_at,
        a.owner.policy_version,
        a.owner.authz_version,
    )
    admitted = ExistingFullAdmission(
        a.tenant,
        a.sync_id,
        a.run_id,
        a.job_id,
        a.job_attempt,
        a.owner,
        a.sync_updated_at,
        a.dataset_updated_at,
        a.dataset_updated_at,
        (),
        a.definition,
        a.binding,
        a.credential_epoch,
        a.plan,
        a.names,
        history,
    )
    return ctx, settings, ExistingFullInput(admitted, ((1, 2),), 128)


def test_public_shape_copy_and_replace_are_not_issued() -> None:
    ctx, settings, source = _unissued_shape()
    for candidate in (source, copy(source), replace(source)):
        with pytest.raises(SyncAdmissionInvalid, match="sync_existing_full_input_unissued"):
            _claim_existing_full_input(ctx, settings, candidate)


def test_private_issuer_does_not_accept_public_input_or_boolean() -> None:
    ctx, settings, source = _unissued_shape()
    for forged in (source, True):
        with pytest.raises(SyncAdmissionInvalid, match="sync_existing_full_input_unissued"):
            _issue_after_reader_close(ctx, settings, source.admission, cast(_Collected, forged))


def test_private_collection_state_cannot_be_marked_twice() -> None:
    # This is a synthetic private value, not a trusted input or EOF proof.
    collected = _Collected((), 0)
    collected._mark_issued()
    with pytest.raises(SyncAdmissionInvalid):
        collected._mark_issued()
