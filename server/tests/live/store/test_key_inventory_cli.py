"""Actual synthetic PostgreSQL read-only key inventory CLI; no key rewrap."""

from __future__ import annotations

import json

import pytest

from datafoundation.admin import admin_main
from datafoundation.config import Secret
from datafoundation.store.sealing import CANARY_NAME, CANARY_PLAINTEXT, platform_aad, seal
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run

pytestmark = [pytest.mark.live, pytest.mark.security]


@pytest.mark.req("14:14-19")
def test_key_inventory_command_observes_but_never_rotates(
    ns_empty_db: MetaDb, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = base_env(db_url=ns_empty_db.app_dsn, admin_url=ns_empty_db.owner_dsn)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("DF_MASTER_KEY_PREVIOUS", raising=False)
    assert admin_main(["migrate"]) == 0
    capsys.readouterr()

    assert admin_main(["keys", "inventory"]) == 1
    missing = json.loads(capsys.readouterr().out)
    assert missing["canary_key_match"] == "missing"
    assert missing["rotation_verified"] is False
    assert (
        run(ns_empty_db.owner_fetch("SELECT count(*) AS n FROM df.platform_secrets"))[0]["n"] == 0
    )

    old = env["DF_MASTER_KEY"]
    sealed = seal(Secret(old), CANARY_PLAINTEXT, platform_aad(CANARY_NAME, 1))
    run(
        ns_empty_db.owner_fetch(
            """INSERT INTO df.platform_secrets
             (name,version,kek_id,wrapped_dek,dek_nonce,nonce,ciphertext)
             VALUES($1,1,$2,$3,$4,$5,$6) RETURNING name""",
            CANARY_NAME,
            sealed.kek_id,
            sealed.wrapped_dek,
            sealed.dek_nonce,
            sealed.nonce,
            sealed.ciphertext,
        )
    )
    query = """SELECT encode(sha256(wrapped_dek || dek_nonce || nonce || ciphertext),'hex')
                      AS digest,version,kek_id,updated_at
                 FROM df.platform_secrets ORDER BY name"""
    before = run(ns_empty_db.owner_fetch(query))

    assert admin_main(["keys", "inventory"]) == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed["canary_key_match"] == "current"
    assert observed["by_wrap_match"] == {"current": 1}
    assert observed["global_snapshot"] is observed["rotation_verified"] is False

    monkeypatch.setenv("DF_MASTER_KEY", random_key())
    assert admin_main(["keys", "inventory"]) == 1
    wrong = json.loads(capsys.readouterr().out)
    assert wrong["canary_key_match"] == "neither"
    assert wrong["observed_single_legacy_key"] is False
    monkeypatch.setenv("DF_MASTER_KEY_PREVIOUS", old)
    assert admin_main(["keys", "inventory"]) == 0
    previous = json.loads(capsys.readouterr().out)
    assert previous["canary_key_match"] == "previous"
    assert previous["observed_single_legacy_key"] is True
    assert previous["rotation_verified"] is False
    assert run(ns_empty_db.owner_fetch(query)) == before
