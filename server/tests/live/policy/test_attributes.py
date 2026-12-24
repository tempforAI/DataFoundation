from dataclasses import replace
from uuid import uuid4

import pytest

from datafoundation.policy.attributes import (
    AttributeDefinition,
    delete_attribute,
    save_attribute_definition,
    set_attribute_values,
)
from datafoundation.policy.decision import Grant, PolicyError
from datafoundation.policy.meta import MetaDenied
from datafoundation.policy.repository import load_snapshot
from datafoundation.policy.service import save_grant
from datafoundation.store import Database
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_attribute_batch_rollback_and_in_use(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tid, owner, admin, member, dep, dataset, col = [uuid4() for _ in range(7)]
        async with db.in_tenant(tid) as tx:
            await tx.execute(
                """INSERT INTO df.tenants(id,org_authz_version,org_synced_at)
                   VALUES($1,1,clock_timestamp())""",
                tid,
            )
            await tx.execute(
                """INSERT INTO df.org_snapshots(tenant_id,authz_version,timezone,generated_at)
                   VALUES($1,1,'UTC',clock_timestamp())""",
                tid,
            )
            await tx.execute(
                "INSERT INTO df.org_departments(tenant_id,id,name) VALUES($1,$2,'D')", tid, dep
            )
            for uid, role in ((owner, "owner"), (admin, "admin"), (member, "member")):
                await tx.execute(
                    """INSERT INTO df.org_members(tenant_id,id,name,status,identity,department_id)
                       VALUES($1,$2,$3,'active',$3,$4)""",
                    tid,
                    uid,
                    role,
                    dep,
                )
            await tx.execute(
                """INSERT INTO df.feature_grants(tenant_id,role_key,features)
                   VALUES($1,'admin',ARRAY['df.policy.manage'])""",
                tid,
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                   VALUES($1,$2,'raw','items','lake','ducklake','upload',$3)""",
                dataset,
                tid,
                owner,
            )
            await tx.execute(
                """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                   logical_type,engine_type,sensitivity)
                   VALUES($1,$2,$3,1,'region','string','VARCHAR','public')""",
                col,
                tid,
                dataset,
            )
        definition = AttributeDefinition("region", "Region", "string", "manual")
        aid = await save_attribute_definition(db, tid, owner, definition)
        await set_attribute_values(db, tid, owner, aid, {admin: ("old",), member: ("north",)})
        with pytest.raises(MetaDenied, match="self_grant_forbidden"):
            await set_attribute_values(db, tid, admin, aid, {admin: ("east",), member: ("east",)})
        snap = await load_snapshot(db, tid, admin, "sql")
        assert snap.principal.attrs["region"] == "old"
        other = await load_snapshot(db, tid, member, "sql")
        assert other.principal.attrs["region"] == "north"
        assert other.principal.policy_version == 3
        with pytest.raises(PolicyError):
            await set_attribute_values(db, tid, owner, aid, {member: (3,), admin: ("east",)})
        await set_attribute_values(db, tid, admin, aid, {member: ("west",)})
        assert (await load_snapshot(db, tid, member, "sql")).principal.attrs["region"] == "west"
        mapping = AttributeDefinition(
            "mapped", "Mapped", "string", "dept_map", dept_map={dep: ("x",)}
        )
        mid = await save_attribute_definition(db, tid, owner, mapping)
        with pytest.raises(MetaDenied):
            await save_attribute_definition(
                db, tid, admin, replace(mapping, dept_map={dep: ("y",)}), attribute_id=mid
            )
        assert (await load_snapshot(db, tid, admin, "sql")).principal.attrs["mapped"] == "x"
        g = Grant(
            tid,
            uuid4(),
            "member",
            str(member),
            "dataset",
            str(dataset),
            frozenset({"query"}),
            row_filter={"col": str(col), "op": "eq", "value": {"var": "$user.attr.region"}},
        )
        await save_grant(db, tid, owner, g)
        with pytest.raises(PolicyError, match="attribute_in_use"):
            await delete_attribute(db, tid, owner, aid)
        with pytest.raises(MetaDenied):
            await delete_attribute(db, tid, admin, mid)
        await delete_attribute(db, tid, owner, mid)
        assert "mapped" not in (await load_snapshot(db, tid, member, "sql")).principal.attrs
        async with db.in_tenant(tid) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.audit_log") == 6
            assert await tx.fetchval("SELECT policy_version FROM df.tenants") == 7

    run(with_db(migrated_db, body))
