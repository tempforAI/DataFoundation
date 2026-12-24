from datetime import UTC, datetime
from uuid import uuid4

import pytest

from datafoundation.policy.decision import PolicyError, decide, decide_resource
from datafoundation.policy.repository import load_snapshot, load_snapshot_tx
from datafoundation.store import Database
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_rls_current_policy_snapshot(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        t1, t2, user, dept, parent, ds1, ds2, col1, col2, source, attr = (
            uuid4() for _ in range(11)
        )
        for tenant, ds, col in ((t1, ds1, col1), (t2, ds2, col2)):
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.tenants(id,org_authz_version,org_synced_at)
                       VALUES($1,42,clock_timestamp())""",
                    tenant,
                )
                await tx.execute(
                    """INSERT INTO df.org_snapshots(tenant_id,authz_version,timezone,generated_at)
                       VALUES($1,42,'UTC',clock_timestamp())""",
                    tenant,
                )
                await tx.execute(
                    """INSERT INTO df.org_departments(tenant_id,id,name,code)
                       VALUES($1,$2,'Parent','P')""",
                    tenant,
                    parent,
                )
                await tx.execute(
                    """INSERT INTO df.org_departments(tenant_id,id,parent_id,name,code)
                       VALUES($1,$2,$3,'Child','C')""",
                    tenant,
                    dept,
                    parent,
                )
                await tx.execute(
                    """INSERT INTO df.org_members(tenant_id,id,name,status,identity,department_id)
                       VALUES($1,$2,'Member','active','member',$3)""",
                    tenant,
                    user,
                    dept,
                )
                await tx.execute(
                    """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                       VALUES($1,$2,'raw','items','lake','ducklake','upload',$3)""",
                    ds,
                    tenant,
                    user,
                )
                await tx.execute(
                    """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                       logical_type,engine_type,sensitivity)
                       VALUES($1,$2,$3,1,'region','string','VARCHAR','public')""",
                    col,
                    tenant,
                    ds,
                )
                await tx.execute(
                    """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                       resource_ref,actions) VALUES($1,'department_tree',$2,'dataset',$3,
                       ARRAY['query'])""",
                    tenant,
                    str(parent),
                    str(ds),
                )
        async with db.in_tenant(t1) as tx:
            await tx.execute(
                """INSERT INTO df.grants(tenant_id,subject_type,resource_type,resource_ref,actions)
                   VALUES($1,'everyone','source',$2,ARRAY['manage'])""",
                t1,
                str(source),
            )
            await tx.execute(
                """INSERT INTO df.user_attributes(id,tenant_id,key,label,value_type,source)
                   VALUES($1,$2,'dept','Department','string','dept_code')""",
                attr,
                t1,
            )
        snap = await load_snapshot(db, t1, user, "sql")
        assert snap.principal.attrs == {"dept": "C"}
        assert snap.principal.authz_version == 42
        assert snap.principal.department_ancestors == {dept, parent}
        assert snap.principal.department_tree == {dept}
        assert [d.id for d in snap.datasets] == [ds1]
        assert decide(
            snap.principal, snap.datasets[0], "query", snap.grants, datetime.now(UTC)
        ).allowed
        assert decide_resource(
            snap.principal, "source", str(source), "manage", snap.grants, datetime.now(UTC)
        )
        other = await load_snapshot(db, t2, user, "sql")
        assert [d.id for d in other.datasets] == [ds2]
        assert not decide_resource(
            other.principal, "source", str(source), "manage", other.grants, datetime.now(UTC)
        )
        async with db.in_tenant(t1) as tx:
            with pytest.raises(PolicyError):
                await load_snapshot_tx(tx, t2, user, "sql")
            await tx.execute("UPDATE df.org_members SET status='disabled' WHERE id=$1", user)
        with pytest.raises(PolicyError, match="member unavailable"):
            await load_snapshot(db, t1, user, "web")
        async with db.in_tenant(t2) as tx:
            await tx.execute(
                "UPDATE df.org_snapshots SET synced_at=clock_timestamp()-interval '11 minutes'"
            )
        with pytest.raises(PolicyError, match="organization unavailable"):
            await load_snapshot(db, t2, user, "agent")

    run(with_db(migrated_db, body))
