"""Real PG operator commands and background-recovery race guards, synthetic tenants only."""

from __future__ import annotations

import json
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from datafoundation.admin import admin_main
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Secret
from datafoundation.store import Database
from datafoundation.store.sealing import seal
from datafoundation.tenancy.principal import Unauthenticated, resolve_session
from datafoundation.tenancy.provision import resume_tenant, suspend_tenant
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import Member, new_member, new_tenant

pytestmark = pytest.mark.live


def test_operator_cli_tenant_quota_suspend_resume_and_counts(
    migrated_db: MetaDb, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def seed(db: Database) -> tuple[UUID, UUID, Member]:
        a = await new_tenant(db, "synthetic A")
        b = await new_tenant(db, "synthetic B")
        member = await new_member(db, a)
        key = Secret(random_key())
        protected = seal(key, b"synthetic secret bytes", b"synthetic aad", kek_id=3)
        for tenant in (a, b):
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.sealed_secrets(tenant_id,owner_kind,owner_id,kek_id,
                         wrapped_dek,dek_nonce,nonce,ciphertext)
                       VALUES($1,'source_credential',$2,$3,$4,$5,$6,$7)""",
                    tenant,
                    uuid4(),
                    protected.kek_id,
                    protected.wrapped_dek,
                    protected.dek_nonce,
                    protected.nonce,
                    protected.ciphertext,
                )
        return a, b, member

    a, b, member = run(with_db(migrated_db, seed))
    for name, value in base_env(
        db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn
    ).items():
        monkeypatch.setenv(name, value)

    def cmd(*args: str, want: int = 0) -> dict[str, Any] | list[Any] | None:
        assert admin_main(list(args)) == want
        capture = capsys.readouterr()
        assert "synthetic secret bytes" not in capture.out + capture.err
        return (
            cast(dict[str, Any] | list[Any], json.loads(capture.out))
            if capture.out.strip()
            else None
        )

    listing = cmd("tenant", "list")
    assert isinstance(listing, list) and {r["id"] for r in listing} == {str(a), str(b)}
    show = cmd("tenant", "show", "--tenant", str(a))
    assert isinstance(show, dict) and show["status"] == "active" and show["lake_bytes_used"] is None
    baseline = show["policy_version"]
    targets = ("--tenant", str(a), "--operator", "fixture.admin", "--yes")
    result = cmd("tenant", "set-quota", *targets, "--file-bytes", "1234")
    assert isinstance(result, dict) and result["changed"] is True
    result = cmd("tenant", "set-quota", *targets, "--file-bytes", "1234")
    assert isinstance(result, dict) and result["changed"] is False
    result = cmd("tenant", "suspend", *targets)
    assert isinstance(result, dict) and result["sessions_ended"] == 1

    async def prove_pause(db: Database) -> None:
        with pytest.raises(Unauthenticated):
            await resolve_session(db, member.token)
        # Actual old background transition cannot overwrite operator hold.
        assert await suspend_tenant(db, a, "installation_disabled", SYSTEM_CLOCK) == 0
        assert not await resume_tenant(db, a, automatic=True)
        async with db.in_tenant(a) as tx:
            assert await tx.fetchval("SELECT suspended_reason FROM df.tenants") == "operator"
            assert await tx.fetchval("SELECT policy_version FROM df.tenants") == baseline + 1
            assert await tx.fetchval("SELECT file_quota_bytes FROM df.tenants") == 1234
            await tx.execute("UPDATE df.zens_installations SET status='disabled'")
        async with db.in_tenant(b) as tx:
            assert await tx.fetchval("SELECT status FROM df.tenants") == "active"
            assert await tx.fetchval("SELECT file_quota_bytes FROM df.tenants") is None

    run(with_db(migrated_db, prove_pause))
    assert cmd("tenant", "resume", *targets, want=1) is None

    async def enable(db: Database) -> None:
        async with db.in_tenant(a) as tx:
            await tx.execute(
                "UPDATE df.zens_installations SET status='active',synced_at=clock_timestamp()"
            )

    run(with_db(migrated_db, enable))
    result = cmd("tenant", "resume", *targets)
    assert isinstance(result, dict) and result["resumed"] is True
    keys = cmd("keys", "status")
    assert (
        isinstance(keys, dict)
        and keys["tenant_envelopes"] == {"3": 2}
        and not keys["rotation_verified"]
    )
    assert keys["tenants_checked"] == 2

    async def verify(db: Database) -> None:
        async with db.in_tenant(a) as tx:
            assert await tx.fetchval("SELECT status FROM df.tenants") == "active"
            assert await tx.fetchval("SELECT policy_version FROM df.tenants") == baseline + 2
            audits = await tx.fetch("SELECT action,actor_kind FROM df.audit_log ORDER BY seq")
            assert [
                (r["action"], r["actor_kind"]) for r in audits if r["actor_kind"] == "operator"
            ] == [
                ("tenant.quota", "operator"),
                ("tenant.suspend", "operator"),
                ("tenant.resume", "operator"),
            ]
        with pytest.raises(Unauthenticated):
            await resolve_session(db, member.token)

    run(with_db(migrated_db, verify))
