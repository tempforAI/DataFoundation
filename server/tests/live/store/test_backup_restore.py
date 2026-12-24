"""Authenticated backup stream and synthetic real PG archive/restore regression."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from datafoundation.config import Role, Settings, load_settings
from datafoundation.store import Database, backup
from datafoundation.store.backup_codec import BackupError
from tests.support.env import base_env, random_key
from tests.support.metadb import NS_OWNER, MetaCluster, MetaDb, run

pytestmark = pytest.mark.live


@pytest.mark.req("14:14-24")
def test_backup_restore_real_metadata_and_files(migrated_db: MetaDb, tmp_path: Path) -> None:
    # All state belongs to the synthetic fixture database and this temporary directory.
    cfg = load_settings(
        base_env(
            db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn, DF_BACKUP_KEY=random_key()
        ),
        Role.TOOLS,
    )
    data = tmp_path / "data"
    backup_root = tmp_path / "backups"
    backup_root.mkdir(mode=0o700)
    for name in ("lake", "files", "incoming"):
        (data / name).mkdir(parents=True)
    (data / "files" / "snapshot").write_text("before")

    async def body() -> None:
        db = await Database.open(cfg.db_url, max_size=2, application_name="df-backup-test")
        try:
            await migrated_db.owner_fetch("CREATE TABLE df.backup_probe(v text NOT NULL)")
            await migrated_db.owner_fetch("INSERT INTO df.backup_probe VALUES('before')")
            dest = await backup.run_backup(cfg, db, data, backup_root)
            assert backup.verify(dest, cfg)["tier"] == 1
            assert dest.stat().st_mode & 0o777 == 0o700
            for path in dest.iterdir():
                assert path.stat().st_mode & 0o777 == 0o600
            await migrated_db.owner_fetch("UPDATE df.backup_probe SET v='after'")
            (data / "files" / "snapshot").write_text("after")
            enc = dest / "files.tar.enc"
            original = enc.read_bytes()
            with enc.open("r+b") as f:
                f.seek(-1, os.SEEK_END)
                f.write(bytes([original[-1] ^ 1]))
            with pytest.raises(BackupError):
                await backup.restore(cfg, db, dest, data, offline=True)
            assert (data / "files" / "snapshot").read_text() == "after"
            assert (await migrated_db.owner_fetch("SELECT v FROM df.backup_probe"))[0][
                "v"
            ] == "after"
            enc.write_bytes(original)
            await backup.restore(cfg, db, dest, data, offline=True)
            assert (data / "files" / "snapshot").read_text() == "before"
            assert (await migrated_db.owner_fetch("SELECT v FROM df.backup_probe"))[0][
                "v"
            ] == "before"
            assert not (data / "incoming" / backup.RESTORE_MARKER).exists()
        finally:
            await db.close()

    run(body())


@pytest.mark.req("14:14-26")
def test_backup_restore_to_fresh_synthetic_database(
    migrated_db: MetaDb, meta_cluster: MetaCluster, tmp_path: Path
) -> None:
    master, key = random_key(), random_key()
    source_data, target_data, back = (tmp_path / x for x in ("source", "target", "backups"))
    back.mkdir(mode=0o700)
    for data in (source_data, target_data):
        for name in ("lake", "files", "incoming"):
            (data / name).mkdir(parents=True)
    (source_data / "files" / "snapshot").write_text("source")
    (target_data / "files" / "old").write_text("old")

    def config(database: MetaDb, master_key: str = master) -> Settings:
        return load_settings(
            base_env(
                db_url=database.app_dsn,
                admin_url=database.owner_dsn,
                DF_MASTER_KEY=master_key,
                DF_BACKUP_KEY=key,
            ),
            Role.TOOLS,
        )

    with meta_cluster.database(NS_OWNER) as target:

        async def body() -> None:
            source = await Database.open(
                config(migrated_db).db_url, max_size=2, application_name="backup-source"
            )
            dest = await Database.open(
                config(target).db_url, max_size=2, application_name="backup-target"
            )
            try:
                await migrated_db.owner_fetch("CREATE TABLE df.backup_probe(v text NOT NULL)")
                await migrated_db.owner_fetch("INSERT INTO df.backup_probe VALUES('source')")
                archive = await backup.run_backup(config(migrated_db), source, source_data, back)
                with pytest.raises(BackupError, match="backup_master_key_mismatch"):
                    await backup.restore(
                        config(target, random_key()), dest, archive, target_data, offline=True
                    )
                assert (target_data / "files" / "old").read_text() == "old"
                assert (await target.owner_fetch("SELECT to_regclass('df.backup_probe') AS probe"))[
                    0
                ]["probe"] is None
                await backup.restore(config(target), dest, archive, target_data, offline=True)
                assert (target_data / "files" / "snapshot").read_text() == "source"
                assert not (target_data / "files" / "old").exists()
                assert (await target.owner_fetch("SELECT v FROM df.backup_probe"))[0][
                    "v"
                ] == "source"
            finally:
                await source.close()
                await dest.close()

        run(body())
