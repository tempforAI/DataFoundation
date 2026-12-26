"""任务种类与内嵌执行器的认领范围,对拍文档原文(08 §2.7、§8.9;05 §2.3)。"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from datafoundation.jobs.kinds import ALL_KINDS, EMBEDDED_KINDS, embedded_may_claim

REPO = Path(__file__).resolve().parents[3]
DOC08 = REPO / "docs" / "08-存储计算与建模.md"
BASELINE = REPO / "server" / "migrations" / "0001_tenancy.sql"
AUDIT = REPO / "server" / "migrations" / "0014_audit_export_kind.sql"
LATEST = REPO / "server" / "migrations" / "0017_master_sync_schedule.sql"

# 08 §2.7 认领一行里三种维护任务写的是中文名,不是种类名。
MAINTENANCE_NAMES = {"审计锚定": "audit_anchor", "审计每日校验": "audit_verify"}


def _claim_row() -> str:
    for line in DOC08.read_text(encoding="utf-8").splitlines():
        if line.startswith("| 认领任务 |"):
            return line
    raise AssertionError("08 §2.7 找不到「认领任务」一行")


def kinds_in_claim_row() -> set[str]:
    """把 08 §2.7「认领任务」一行里内嵌执行器那一格解析成种类集合(以该行为准,不另写数目)。"""
    cell = _claim_row().split("|")[2]
    embedded_part = cell.split("不写数据文件")[1].split("`file_ingest` 等")[0]
    kinds = set(re.findall(r"`([a-z_]+)`", embedded_part))
    for name, kind in MAINTENANCE_NAMES.items():
        if name in embedded_part:
            kinds.add(kind)
    if "保留清理" in embedded_part:
        kinds.add("retention_cleanup")
    return kinds


@pytest.mark.req("08:S-10")
@pytest.mark.req("14:14-21")
def test_embedded_kinds_match_08_section_2_7_row() -> None:
    assert kinds_in_claim_row() == set(EMBEDDED_KINDS)
    # 写数据文件的种类一律不认领(02 §3.1、HC-16)。
    for kind in ("file_ingest", "sync_run", "model_run", "lake_maintenance", "quality_check"):
        assert not embedded_may_claim(kind)


def test_all_kinds_match_the_baseline_check_constraint() -> None:
    sql = BASELINE.read_text(encoding="utf-8")
    block = sql.split("CONSTRAINT df_jobs_kind_check CHECK (kind IN (")[1].split("))")[0]
    assert tuple(re.findall(r"'([a-z_]+)'", block)) == tuple(
        k for k in ALL_KINDS if k not in {"audit_export_run", "master_sync_schedule"}
    )
    historic = (
        AUDIT.read_text(encoding="utf-8")
        .split("CONSTRAINT df_jobs_kind_check CHECK (kind IN (")[1]
        .split("))")[0]
    )
    assert tuple(re.findall(r"'([a-z_]+)'", historic)) == tuple(
        k for k in ALL_KINDS if k != "master_sync_schedule"
    )
    updated = (
        LATEST.read_text(encoding="utf-8")
        .split("CONSTRAINT df_jobs_kind_check CHECK (kind IN (")[1]
        .split("))")[0]
    )
    assert tuple(re.findall(r"'([a-z_]+)'", updated)) == ALL_KINDS


def test_embedded_kinds_are_known_except_the_phase_four_kind() -> None:
    # zens_event_apply 期四才进表约束(05 §10A);其余都必须是现有种类。
    assert set(EMBEDDED_KINDS) - set(ALL_KINDS) == {"zens_event_apply"}
    assert not embedded_may_claim("master_sync_schedule")
