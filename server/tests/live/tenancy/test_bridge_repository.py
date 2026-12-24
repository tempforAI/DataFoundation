"""Real meta database checks for server-side SSO states, sessions and replay claims."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from datafoundation.bridge.repository import LoginRepository
from datafoundation.bridge.sso import LoginState
from datafoundation.store import Database
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import ensure_test_pair

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_state_single_use_session_tenant_binding_and_replay(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        await ensure_test_pair(db)
        repo = LoginRepository(db)
        tenant, install, user, account, other = (uuid4() for _ in range(5))
        for tid in (tenant, other):
            async with db.in_tenant(tid) as tx:
                await tx.execute("INSERT INTO df.tenants(id) VALUES($1)", tid)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.zens_installations
                   (tenant_id,installation_id,service_account_id,status)
                   VALUES($1,$2,$3,'active')""",
                tenant,
                install,
                account,
            )
            await tx.execute(
                """INSERT INTO df.org_members(tenant_id,id,name,status,identity)
                   VALUES($1,$2,'test','active','member')""",
                tenant,
                user,
            )
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.org_snapshots(tenant_id,authz_version,timezone,generated_at)
                   VALUES($1,1,'UTC',clock_timestamp())""",
                tenant,
            )
            await tx.execute(
                "UPDATE df.tenants SET org_synced_at=clock_timestamp() WHERE id=$1", tenant
            )
        assert await repo.installation_exists(str(tenant), str(install))
        assert not await repo.installation_exists(str(other), str(install))
        transaction_hash = hashlib.sha256(b"example").digest()
        state = LoginState(
            "s" * 43, bytes(32), "v" * 43, "/app/", datetime.now(UTC) + timedelta(minutes=9)
        )
        await repo.save(transaction_hash, state)
        assert await repo.consume(transaction_hash, "wrong") is None
        consumed = await asyncio.gather(
            repo.consume(transaction_hash, state.state), repo.consume(transaction_hash, state.state)
        )
        assert sum(x is not None for x in consumed) == 1
        assert await repo.consume(transaction_hash, state.state) is None

        session_hash = hashlib.sha256(b"session").digest()
        assert not await repo.create_session(
            tenant_id=str(other),
            installation_id=str(install),
            user_id=str(user),
            cookie_hash=session_hash,
        )
        assert await repo.create_session(
            tenant_id=str(tenant),
            installation_id=str(install),
            user_id=str(user),
            cookie_hash=session_hash,
        )
        async with db.platform() as tx:
            row = await tx.fetchrow("SELECT tenant_id FROM df.resolve_session($1)", session_hash)
            assert row is not None and row["tenant_id"] == tenant
        async with db.in_tenant(other) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.web_sessions") == 0
        jti = str(uuid4())
        expires = int(datetime.now(UTC).timestamp()) + 120
        claims = await asyncio.gather(
            repo.claim_replay(str(tenant), jti, "action", expires),
            repo.claim_replay(str(tenant), jti, "action", expires),
        )
        assert sorted(claims) == [False, True]
        async with db.in_tenant(tenant) as tx:
            await tx.execute("UPDATE df.org_members SET status='disabled' WHERE id=$1", user)
        assert not await repo.create_session(
            tenant_id=str(tenant),
            installation_id=str(install),
            user_id=str(user),
            cookie_hash=bytes(32),
        )

    run(with_db(migrated_db, body))
