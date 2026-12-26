"""从《05-数据模型》抽出迁移文件应有的内容(05 §1.7:第 2–10 节的 sql 代码块按顺序就是 9 个基线文件)。

迁移文件是《05》的落地副本,两边任何一边改了另一边没跟,`tests/migrations/test_doc_contract.py`
就失败——这样「文档说建了的表程序里没有」不会静默发生(00 §2.3 文档与代码一致)。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
DOC05 = REPO / "docs" / "05-数据模型.md"

# 05 §1.7 表:文件名 ← 小节标题里的反引号文件名。期四增量原拟 0010,因期一修复已顺延(《22》)。
BASELINES = (
    "0001_tenancy",
    "0002_connect",
    "0003_policy",
    "0004_actions_master",
    "0005_pipeline",
    "0006_semantic",
    "0007_ai",
    "0008_openapi",
    "0009_audit",
)
FORWARD_MIGRATIONS = (
    "0010_jobs_recovery",
    "0011_audit_anchor_order",
    "0012_master_sync_identity",
    "0013_ai_usage_reservations",
    "0014_audit_export_kind",
    "0015_source_object_identity",
    "0016_agent_result_watermarks",
    "0017_master_sync_schedule",
    "0018_key_epoch_fence",
    "0019_quality_binding",
    "0020_lake_provision_attempt",
    "0021_sync_initial_attempt",
    "0022_initial_publication_receipt",
)
_SECTION = re.compile(r"^## [0-9A-Z]+\. (?:\d{4} .*?\(`(\d{4}_[a-z0-9_]+)\.sql`\)|.*)$")
# §2.2 末的迁移版本表由执行器自己建(05 §1.7 第 1 步),不在基线文件里。
_RUNNER_OWNED = "CREATE TABLE IF NOT EXISTS df.df_schema_migrations"
_SELFCHECK_HEAD = "## 11. "


def _sql_blocks(lines: list[str]) -> list[str]:
    blocks: list[str] = []
    current: list[str] | None = None
    for line in lines:
        if current is None:
            if line.strip() == "```sql":
                current = []
        elif line.strip() == "```":
            blocks.append("\n".join(current) + "\n")
            current = None
        else:
            current.append(line)
    return blocks


def _sections(text: str) -> dict[str, list[str]]:
    """按二级标题切分;键是迁移文件名(域小节)或标题行本身(其他小节)。"""
    out: dict[str, list[str]] = {}
    key = ""
    for line in text.splitlines():
        if line.startswith("## "):
            match = _SECTION.match(line)
            key = match.group(1) if match and match.group(1) else line
            out[key] = []
        elif key:
            out[key].append(line)
    return out


def expected_baselines(doc: Path = DOC05) -> dict[str, str]:
    """{版本名: 文件内容};多个代码块之间空一行拼接。"""
    sections = _sections(doc.read_text(encoding="utf-8"))
    result: dict[str, str] = {}
    for version in BASELINES:
        blocks = [b for b in _sql_blocks(sections[version]) if _RUNNER_OWNED not in b]
        result[version] = "\n".join(blocks)
    return result


def expected_forward_migrations(doc: Path = DOC05) -> dict[str, str]:
    """已施工的前向迁移与《05》DDL 保持逐字一致,未施工增量不计入。"""
    sections = _sections(doc.read_text(encoding="utf-8"))
    return {version: "\n".join(_sql_blocks(sections[version])) for version in FORWARD_MIGRATIONS}


def expected_selfcheck(doc: Path = DOC05) -> str:
    """05 §11 的可验证检查(执行器在全部文件执行后、提交前运行)。"""
    sections = _sections(doc.read_text(encoding="utf-8"))
    for key, lines in sections.items():
        if key.startswith(_SELFCHECK_HEAD):
            blocks = _sql_blocks(lines)
            if len(blocks) != 1:
                raise ValueError("05 §11 应恰有一个 sql 代码块")
            return blocks[0]
    raise ValueError("05 缺 §11")


def expected_schema_migrations_ddl(doc: Path = DOC05) -> str:
    sections = _sections(doc.read_text(encoding="utf-8"))
    for block in _sql_blocks(sections["0001_tenancy"]):
        if _RUNNER_OWNED in block:
            return block
    raise ValueError("05 §2.2 缺迁移版本表 DDL")
