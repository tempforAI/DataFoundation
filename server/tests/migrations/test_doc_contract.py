"""迁移文件与《05》逐字一致(05 §1.7「第 2–10 节的 sql 代码块就是 9 个基线文件」;00 §2.3)。

文档是契约:改表结构先改《05》,再改迁移文件(或反过来),两边不一致本用例失败。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from datafoundation.store import migrate
from tests.support import doc_sql

MIGRATIONS = Path(migrate.MIGRATIONS_DIR)
SQL_DIR = Path(migrate.__file__).parent / "sql"


@pytest.mark.req("05:05-01")
def test_baseline_files_equal_doc_blocks() -> None:
    expected = doc_sql.expected_baselines() | doc_sql.expected_forward_migrations()
    actual = {p.stem: p.read_text(encoding="utf-8") for p in sorted(MIGRATIONS.glob("*.sql"))}
    assert list(actual) == [*doc_sql.BASELINES, *doc_sql.FORWARD_MIGRATIONS]
    for version, text in expected.items():
        assert actual[version] == text, f"{version}.sql 与《05》不一致"


def test_runner_sql_equals_doc_blocks() -> None:
    assert (SQL_DIR / "selfcheck.sql").read_text(encoding="utf-8") == doc_sql.expected_selfcheck()
    assert (SQL_DIR / "schema_migrations.sql").read_text(
        encoding="utf-8"
    ) == doc_sql.expected_schema_migrations_ddl()


def test_no_concurrent_index_in_migrations() -> None:
    """05 §1.7 第 8 条:迁移在一个事务里执行,不能用 CREATE INDEX CONCURRENTLY。"""
    for path in MIGRATIONS.glob("*.sql"):
        assert not re.search(r"(?i)\bCONCURRENTLY\b", path.read_text(encoding="utf-8")), path.name


def test_load_migrations_hashes_raw_bytes(tmp_path: Path) -> None:
    (tmp_path / "0002_b.sql").write_bytes(b"SELECT 2;\r\n")
    (tmp_path / "0001_a.sql").write_bytes(b"SELECT 1;\n")
    loaded = migrate.load_migrations(tmp_path)
    assert [m.version for m in loaded] == ["0001_a", "0002_b"]
    import hashlib

    assert loaded[1].sha256 == hashlib.sha256(b"SELECT 2;\r\n").hexdigest()
    (tmp_path / "bad-name.sql").write_text("SELECT 1;")
    with pytest.raises(ValueError):
        migrate.load_migrations(tmp_path)


def test_compare_detects_digest_and_downgrade() -> None:
    files = [migrate.Migration("0001_a", "1" * 64, ""), migrate.Migration("0002_b", "2" * 64, "")]
    assert [m.version for m in migrate._compare({"0001_a": "1" * 64}, files)] == ["0002_b"]
    with pytest.raises(migrate.MigrationError) as caught:
        migrate._compare({"0001_a": "f" * 64}, files)
    assert caught.value.code == "digest_mismatch"
    with pytest.raises(migrate.MigrationError) as caught:
        migrate._compare({"0003_c": "3" * 64}, files)
    assert caught.value.code == "downgrade"
