"""Reserved synthetic hypothesis; no actual historical semantics asserted."""

from pathlib import PurePosixPath
from typing import TypedDict
from uuid import UUID

import pytest

from datafoundation.store.lake_backup_inventory import LakeInventoryInvalid
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_history_observation import candidate_union

_ID = LakeCatalogIdentity(UUID("3f8bccc5-b1e0-4c81-b06f-dd0df67e36b4"))
_ROOT = PurePosixPath("/synthetic")


class _Rows(TypedDict):
    snapshots: list[int]
    schemas: list[dict[str, object]]
    tables: list[dict[str, object]]
    data: list[dict[str, object]]
    deletes: list[dict[str, object]]


def _rows() -> _Rows:
    return {
        "snapshots": [1, 2, 3],
        "schemas": [
            dict(
                schema_id=1,
                begin_snapshot=1,
                end_snapshot=None,
                path="raw/",
                path_is_relative=True,
                parent_schema_id=None,
            )
        ],
        "tables": [
            dict(
                table_id=2,
                schema_id=1,
                begin_snapshot=1,
                end_snapshot=None,
                path="table/",
                path_is_relative=True,
            )
        ],
        "data": [
            dict(
                data_file_id=1,
                table_id=2,
                begin_snapshot=1,
                end_snapshot=3,
                path="first.parquet",
                path_is_relative=True,
                file_format="parquet",
                file_size_bytes=10,
            ),
            dict(
                data_file_id=2,
                table_id=2,
                begin_snapshot=3,
                end_snapshot=None,
                path="next.parquet",
                path_is_relative=True,
                file_format="parquet",
                file_size_bytes=20,
            ),
        ],
        "deletes": [
            dict(
                delete_file_id=1,
                data_file_id=1,
                table_id=2,
                begin_snapshot=2,
                end_snapshot=3,
                path="deleted.parquet",
                path_is_relative=True,
                format="parquet",
                file_size_bytes=5,
            )
        ],
    }


def test_candidate_union_is_not_approval() -> None:
    # Fixture row dictionaries model a hypothesis only.
    rows = _rows()
    result = candidate_union(_ID, trusted_data_root=_ROOT, **rows)
    assert sorted(r.size for r in result.references) == [5, 10, 20]
    assert not result.approval_issued


def test_wrong_retained_delete_link_rejected() -> None:
    rows = _rows()
    rows["deletes"][0]["data_file_id"] = 999
    with pytest.raises(LakeInventoryInvalid):
        candidate_union(_ID, trusted_data_root=_ROOT, **rows)


def test_untrusted_absolute_file_path_rejected() -> None:
    rows = _rows()
    rows["data"][0]["path"] = "/outside/first.parquet"
    rows["data"][0]["path_is_relative"] = False
    with pytest.raises(LakeInventoryInvalid):
        candidate_union(_ID, trusted_data_root=_ROOT, **rows)
