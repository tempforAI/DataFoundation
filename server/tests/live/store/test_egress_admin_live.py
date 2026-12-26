"""Actual PostgreSQL SaaS rules through the CLI and production policy loader.

No DNS/network is used: addresses passed to the real reusable policy are
synthetic controlled fixtures. No actual tenant or credentials are accessed.
"""

from __future__ import annotations

import ipaddress
import json
from datetime import timedelta
from uuid import UUID

import pytest

from datafoundation.admin import admin_main
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, load_settings
from datafoundation.connect.egress import EgressDenied
from datafoundation.connect.file_http_source import FileHttpSources
from datafoundation.store import Database
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_tenant

pytestmark = pytest.mark.live


def test_egress_operator_rule_lifecycle_and_runtime_projection(
    migrated_db: MetaDb, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def seed(db: Database) -> tuple[UUID, UUID]:
        return await new_tenant(db), await new_tenant(db)

    a, b = run(with_db(migrated_db, seed))
    env = base_env(
        db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn, DF_DEPLOY_MODE="saas"
    )
    for key, val in env.items():
        monkeypatch.setenv(key, val)
    expiry = (SYSTEM_CLOCK.now() + timedelta(days=2)).date().isoformat()
    opts = ("--tenant", str(a), "--operator", "fixture.admin", "--yes")
    assert (
        admin_main(
            [
                "egress",
                "allow",
                *opts,
                "--target",
                "10.16.0.0/24",
                "--note",
                "fixture private network",
                "--expires",
                expiry,
            ]
        )
        == 0
    )
    rule = UUID(json.loads(capsys.readouterr().out)["rule_id"])
    assert (
        admin_main(
            [
                "egress",
                "allow",
                *opts,
                "--target",
                "10.16.0.0/24",
                "--note",
                "duplicate fixture",
                "--expires",
                expiry,
            ]
        )
        == 1
    )
    assert capsys.readouterr().err.strip() == "egress: rule_already_exists"
    assert admin_main(["egress", "restrict", *opts, "--target", "source.synthetic.invalid"]) == 0
    restricted = UUID(json.loads(capsys.readouterr().out)["rule_id"])
    assert admin_main(["egress", "list", "--tenant", str(a)]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert len(listing) == 2 and all(r["active"] for r in listing)
    assert admin_main(["egress", "list", "--tenant", str(b)]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert (
        admin_main(
            [
                "egress",
                "remove",
                "--tenant",
                str(b),
                "--operator",
                "fixture.admin",
                "--yes",
                "--rule",
                str(rule),
            ]
        )
        == 1
    )
    assert capsys.readouterr().err.strip() == "egress: rule_not_found"
    cfg = load_settings(env, Role.SERVER)
    ip = ipaddress.ip_address("10.16.0.15")

    async def inspect(db: Database) -> None:
        actual = FileHttpSources(db, cfg)
        async with db.in_tenant(a) as tx:
            policy = await actual._policy(tx)
            assert policy.validate("source.synthetic.invalid", 443, (ip,)) == (ip,)
            with pytest.raises(EgressDenied):
                policy.validate("another.synthetic.invalid", 443, (ip,))
            with pytest.raises(EgressDenied):
                policy.validate(
                    "source.synthetic.invalid", 443, (ipaddress.ip_address("169.254.169.254"),)
                )
        async with db.in_tenant(b) as tx:
            other = await actual._policy(tx)
            with pytest.raises(EgressDenied):
                other.validate("source.synthetic.invalid", 443, (ip,))

    run(with_db(migrated_db, inspect))
    # Synthetic owner-only clock setup: advance one rule's stored deadline to
    # the past without sleeping. The real loader itself checks database time.
    run(
        migrated_db.super_execute(
            "UPDATE df.tenant_egress_rules "
            "SET expires_at=clock_timestamp()-interval '1 minute' WHERE id=$1",
            rule,
        )
    )

    async def expired(db: Database) -> None:
        async with db.in_tenant(a) as tx:
            policy = await FileHttpSources(db, cfg)._policy(tx)
            with pytest.raises(EgressDenied):
                policy.validate("source.synthetic.invalid", 443, (ip,))

    run(with_db(migrated_db, expired))
    for identifier in (rule, restricted):
        assert admin_main(["egress", "remove", *opts, "--rule", str(identifier)]) == 0
        assert json.loads(capsys.readouterr().out) == {"removed": str(identifier)}

    async def verify(db: Database) -> None:
        async with db.in_tenant(a) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.tenant_egress_rules") == 0
            assert await tx.fetchval("SELECT policy_version FROM df.tenants") == 5
            audits = await tx.fetch(
                "SELECT action,actor_kind,after,before FROM df.audit_log "
                "WHERE actor_kind='operator' ORDER BY seq"
            )
            assert [r["action"] for r in audits] == [
                "egress.rule_add",
                "egress.rule_add",
                "egress.rule_remove",
                "egress.rule_remove",
            ]
            assert "10.16.0.0" not in str(audits) and "fixture private network" not in str(audits)
        async with db.in_tenant(b) as tx:
            assert await tx.fetchval("SELECT policy_version FROM df.tenants") == 1

    run(with_db(migrated_db, verify))
