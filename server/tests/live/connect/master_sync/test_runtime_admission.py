"""Actual PostgreSQL capability heartbeat compatibility, independent of entrypoints."""

import pytest
from fastapi import FastAPI, Request

from datafoundation.ai.runtime import catalog_available
from datafoundation.config import Role, load_settings
from datafoundation.connect.master_sync.runtime import master_available
from datafoundation.gateway.exports.routes import _worker
from datafoundation.store import Database
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_actual_master_capability_heartbeat(migrated_db: MetaDb) -> None:
    settings = load_settings(base_env(DF_JOBS_EMBEDDED="true"), Role.SERVER)

    async def body(db: Database) -> None:
        app = FastAPI()
        app.state.db = db
        app.state.settings = settings
        request = Request({"type": "http", "app": app})

        async def add(identifier: str, role: str, age: int = 0) -> None:
            async with db.platform() as tx:
                await tx.execute(
                    """INSERT INTO df.df_worker_heartbeats
                       (worker_id,host,role,version,started_at,beat_at)
                       VALUES($1,'fixture',$2,'synthetic',clock_timestamp(),
                              clock_timestamp()-make_interval(secs=>$3))""",
                    identifier,
                    role,
                    float(age),
                )

        await add("fixture:1:export-audit-catalog-01234567", "worker")
        await add("fixture:2:embedded-export-audit-catalog-01234567:master-file-v1", "embedded")
        await add("fixture:3:export-audit-catalog-01234567:master-file-v1", "worker", 91)
        await add("fixture:4:export-audit-catalog-01234567:master-file-v1:extra", "worker")
        assert not await master_available(db, settings)
        assert await catalog_available(db, settings)
        await _worker(request, audit=True)
        await add("fixture:5:export-audit-catalog-01234567:master-file-v1", "worker")
        assert await master_available(db, settings)
        # The unchanged existing third-segment gates still recognize this
        # combined worker with the independent master capability fourth field.
        async with db.platform() as tx:
            await tx.execute(
                "DELETE FROM df.df_worker_heartbeats WHERE worker_id <> $1",
                "fixture:5:export-audit-catalog-01234567:master-file-v1",
            )
        assert await catalog_available(db, settings)
        await _worker(request)
        await _worker(request, audit=True)
        worker_role = load_settings(base_env(), Role.WORKER)
        assert not await master_available(db, worker_role)

    run(with_db(migrated_db, body))
