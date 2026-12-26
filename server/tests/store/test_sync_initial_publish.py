"""Pure whole-directory observation shape; not an actual native receipt."""

from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from datafoundation.engine.lake_sync_append import LakeTarget
from datafoundation.engine.lake_sync_full import FullCommit
from datafoundation.engine.lake_sync_initial import InitialFullWitness
from datafoundation.engine.lake_sync_initial_verify import VerifiedInitialSnapshot
from datafoundation.pipeline.sync_initial_publish import (
    InitialPublicationUnconfirmed,
    _single_current_inventory_observation,
)


def test_only_complete_same_single_table_directory() -> None:
    target = LakeTarget(uuid4(), uuid4(), "raw_orders", 1, 2, uuid4())
    commit = FullCommit(uuid4(), target.dataset_id, "a" * 64, 0, 2)
    snapshot = VerifiedInitialSnapshot(
        InitialFullWitness(target, 3, commit), datetime.now(UTC), 2, 1, 123
    )
    row = (target.schema_id, target.table_id, target.table_uuid, 123, 0)
    observed = _single_current_inventory_observation(snapshot, [row], (3,))
    assert observed.snapshot is snapshot and observed.tables == 1 and observed.bytes_used == 123
    empty_witness = replace(snapshot.witness, commit=replace(commit, current_rows=0))
    empty_bytes = replace(snapshot, witness=empty_witness, file_bytes=0, file_count=0, rows=0)
    assert (
        _single_current_inventory_observation(empty_bytes, [(*row[:3], 0, 0)], (3,)).bytes_used == 0
    )
    for result, latest in (
        ([], (3,)),
        ([row, row], (3,)),
        ((row,), (3,)),
        ([list(row)], (3,)),
        ([(True, *row[1:])], (3,)),
        ([(row[0], 3, *row[2:])], (3,)),
        ([(*row[:2], uuid4(), *row[3:])], (3,)),
        ([(*row[:2], str(row[2]), *row[3:])], (3,)),
        ([(*row[:3], 124, 0)], (3,)),
        ([(*row[:3], 123, 1)], (3,)),
        ([(*row[:3], False, 0)], (3,)),
        ([(*row[:3], 123, -1)], (3,)),
        ([(*row[:3], 1 << 63, 0)], (3,)),
        ([row], (4,)),
        ([row], None),
        ([row], (True,)),
    ):
        with pytest.raises(InitialPublicationUnconfirmed):
            _single_current_inventory_observation(snapshot, result, latest)
