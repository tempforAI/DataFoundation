from dataclasses import replace
from uuid import uuid4

import pytest

from datafoundation.policy.decision import Grant
from datafoundation.policy.meta import MetaDenied
from datafoundation.policy.service import (
    PolicyConflict,
    delete_grant,
    save_grant,
    set_role_features,
)
from datafoundation.store import Database
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_grant_cas_version_audit_and_self_rejection(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tid, owner, admin, member = [uuid4() for _ in range(4)]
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
            for uid, role in ((owner, "owner"), (admin, "admin"), (member, "member")):
                await tx.execute(
                    """INSERT INTO df.org_members(tenant_id,id,name,status,identity)
                       VALUES($1,$2,$3,'active',$3)""",
                    tid,
                    uid,
                    role,
                )
                await tx.execute(
                    "INSERT INTO df.org_roles(tenant_id,key,name) VALUES($1,$2,$2)", tid, role
                )
            await tx.execute(
                """INSERT INTO df.feature_grants(tenant_id,role_key,features)
                   VALUES($1,'admin',ARRAY['df.policy.manage'])""",
                tid,
            )
        proposed = Grant(
            tid,
            uuid4(),
            "role",
            "admin",
            "all",
            None,
            frozenset({"query"}),
            column_default="visible",
        )
        created = await save_grant(db, tid, owner, proposed)
        assert created.id != proposed.id and created.version == 1 and created.policy_version == 2
        updated = await save_grant(
            db, tid, owner, replace(proposed, id=created.id), expected_version=1, note="approved"
        )
        assert updated.version == 2 and updated.policy_version == 3
        with pytest.raises(PolicyConflict):
            await save_grant(db, tid, owner, replace(proposed, id=created.id), expected_version=1)
        with pytest.raises(MetaDenied, match="self_grant_forbidden"):
            await delete_grant(db, tid, admin, created.id, 2)
        with pytest.raises(MetaDenied, match="self_grant_forbidden"):
            await save_grant(db, tid, admin, proposed)
        with pytest.raises(MetaDenied):
            await save_grant(db, tid, member, proposed)
        self_version = await set_role_features(
            db, tid, owner, "member", frozenset({"df.catalog.view"})
        )
        assert self_version == 4
        with pytest.raises(MetaDenied, match="self_grant_forbidden"):
            await set_role_features(db, tid, admin, "admin", frozenset())
        assert await delete_grant(db, tid, owner, created.id, 2) == 5
        async with db.in_tenant(tid) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.grants") == 0
            assert await tx.fetchval("SELECT count(*) FROM df.audit_log") == 4
            assert await tx.fetchval("SELECT policy_version FROM df.tenants") == 5

    run(with_db(migrated_db, body))


def test_save_schema_with_declared_attribute_and_ontology(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        from datetime import UTC, datetime

        from datafoundation.policy.decision import PolicyError, VisibleSet, decide
        from datafoundation.policy.repository import load_snapshot

        tid, owner, member, ds, col, attr = [uuid4() for _ in range(6)]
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
            for uid, role in ((owner, "owner"), (member, "member")):
                await tx.execute(
                    """INSERT INTO df.org_members(tenant_id,id,name,status,identity)
                       VALUES($1,$2,$3,'active',$3)""",
                    tid,
                    uid,
                    role,
                )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                   VALUES($1,$2,'raw','items','lake','ducklake','upload',$3)""",
                ds,
                tid,
                owner,
            )
            await tx.execute(
                """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                   logical_type,engine_type,sensitivity)
                   VALUES($1,$2,$3,1,'region','string','VARCHAR','public')""",
                col,
                tid,
                ds,
            )
            await tx.execute(
                """INSERT INTO df.user_attributes(id,tenant_id,key,label,value_type,source)
                   VALUES($1,$2,'region','Region','string','manual')""",
                attr,
                tid,
            )
            await tx.execute(
                """INSERT INTO df.user_attribute_values(tenant_id,attribute_id,user_id,value_list,
                   source) VALUES($1,$2,$3,'["east"]','manual')""",
                tid,
                attr,
                member,
            )
            await tx.execute(
                """INSERT INTO df.zens_ontology_cache(tenant_id,ontology_seq,doc)
                   VALUES($1,1,'{"format":1,"object_types":[{"key":"item","semantics":{"identity":
                   ["region"]},"properties":[{"key":"region"}]}]}')""",
                tid,
            )
        g = Grant(
            tid,
            uuid4(),
            "member",
            str(member),
            "dataset",
            str(ds),
            frozenset({"query"}),
            row_filter={"col": str(col), "op": "eq", "value": {"var": "$user.attr.region"}},
        )
        await save_grant(db, tid, owner, g)
        inherited = replace(
            g,
            row_filter={
                "inherit_object": {"object": "item", "match": "identity", "columns": [str(col)]}
            },
        )
        await save_grant(db, tid, owner, inherited)
        with pytest.raises(PolicyError):
            await save_grant(
                db,
                tid,
                owner,
                replace(g, row_filter={"col": str(col), "op": "eq", "value": {"var": "$unknown"}}),
            )
        snap = await load_snapshot(db, tid, member, "sql")
        result = decide(
            snap.principal,
            snap.datasets[0],
            "query",
            snap.grants,
            datetime.now(UTC),
            visible_sets={("item", "identity"): VisibleSet(False, (("north",),))},
        )
        assert result.allowed and len(result.relations) == 1
        assert "east" in result.rows.sql()
        async with db.in_tenant(tid) as tx:
            await tx.execute(
                "UPDATE df.zens_ontology_cache SET checked_at=clock_timestamp()-"
                "interval '11 minutes'"
            )
        with pytest.raises(PolicyError):
            await save_grant(db, tid, owner, inherited)

    run(with_db(migrated_db, body))
