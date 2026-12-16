"""从《12》§5 错误码总表读出「码 → HTTP 状态」(§5.1–§5.8、§5.10;§5.9 不是 HTTP 错误,不算)。

`api/error_codes.py` 的表与这里读出的逐条一致(12:12-03 的表格部分)。
"""

from __future__ import annotations

import re
from pathlib import Path

DOC12 = Path(__file__).resolve().parents[3] / "docs" / "12-数据基座接口契约.md"
_ROW = re.compile(r"^\| `([a-z0-9_]+)` \| (\d{3}) \|")


def doc_error_codes(doc: Path = DOC12) -> dict[str, tuple[int, str]]:
    """{code: (status, 小节)};同一码在多节出现时取先出现的(12 §5 首段「先定义者为准」)。"""
    text = doc.read_text(encoding="utf-8")
    start = text.index("## 5. 错误码总表")
    end = text.index("\n## 6", start)
    section = ""
    found: dict[str, tuple[int, str]] = {}
    for line in text[start:end].splitlines():
        heading = re.match(r"^### (5\.\d+)", line)
        if heading:
            section = heading.group(1)
            continue
        if section == "5.9":
            continue
        row = _ROW.match(line)
        if row:
            found.setdefault(row.group(1), (int(row.group(2)), section))
    return found


def conflicting_codes(doc: Path = DOC12) -> list[str]:
    """同一码在不同行写了不同状态(违反「每个码只对应一个 HTTP 状态」)。"""
    text = doc.read_text(encoding="utf-8")
    seen: dict[str, int] = {}
    bad: list[str] = []
    for line in text.splitlines():
        row = _ROW.match(line)
        if row:
            code, status = row.group(1), int(row.group(2))
            if seen.setdefault(code, status) != status:
                bad.append(code)
    return bad
