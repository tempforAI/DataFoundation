from uuid import uuid4

import pytest

from datafoundation.policy.decision import Grant, PolicyError, decide
from datafoundation.policy.repository import load_app_snapshot, load_snapshot, new_snapshot_cache
from datafoundation.policy.service import delete_grant, save_grant
from datafoundation.store import Database
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_two_policy_instances_immediate_revocation_and_app_org_independence(
    migrated_db: MetaDb,
) -> None:
    async def body(db: Database) -> None:
        from datetime import UTC, datetime

        t = await new_tenant(db)
        owner = await new_member(db, t, identity="owner")
        user = await new_member(db, t)
        ds, col, app = uuid4(), uuid4(), uuid4()
        async with db.in_tenant(t) as tx:
            await tx.execute("UPDATE df.tenants SET org_authz_version=1")
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                   VALUES($1,$2,'raw','items','lake','ducklake','upload',$3)""",
                ds,
                t,
                owner.user_id,
            )
            await tx.execute(
                """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                   logical_type,engine_type,sensitivity)
                   VALUES($1,$2,$3,1,'region','string','VARCHAR','public')""",
                col,
                t,
                ds,
            )
            await tx.execute(
                """INSERT INTO df.apps(id,tenant_id,name,owner_id)
                   VALUES($1,$2,'Application',$3)""",
                app,
                t,
                owner.user_id,
            )
        a, b = new_snapshot_cache(), new_snapshot_cache()
        g = Grant(t, uuid4(), "member", str(user.user_id), "dataset", str(ds), frozenset({"query"}))
        result = await save_grant(db, t, owner.user_id, g)
        for cache in (a, b):
            snap = await load_snapshot(db, t, user.user_id, "web", cache=cache)
            assert decide(
                snap.principal, snap.datasets[0], "query", snap.grants, datetime.now(UTC)
            ).allowed
        await delete_grant(db, t, owner.user_id, result.id, result.version)
        for cache in (a, b):
            snap = await load_snapshot(db, t, user.user_id, "web", cache=cache)
            assert not decide(
                snap.principal, snap.datasets[0], "query", snap.grants, datetime.now(UTC)
            ).allowed
        app_grant = Grant(t, uuid4(), "app", str(app), "dataset", str(ds), frozenset({"query"}))
        await save_grant(db, t, owner.user_id, app_grant)
        async with db.in_tenant(t) as tx:
            await tx.execute(
                "UPDATE df.org_snapshots SET synced_at=clock_timestamp()-interval '11 minutes'"
            )
        with pytest.raises(PolicyError):
            await load_snapshot(db, t, user.user_id, "web", cache=a)
        snap = await load_app_snapshot(db, t, app)
        assert decide(
            snap.principal, snap.datasets[0], "query", snap.grants, datetime.now(UTC)
        ).allowed
        async with db.in_tenant(t) as tx:
            await tx.execute("UPDATE df.apps SET status='disabled' WHERE id=$1", app)
        with pytest.raises(PolicyError):
            await load_app_snapshot(db, t, app)

    run(with_db(migrated_db, body))
