"""审计链式锚定与每日校验(15 T-21、DV-21;05 §10 末「锚定窗口」「规范化序列」;14 §8.2 锚定摘要行)。

- **锚定**(每租户每 5 分钟,任务 `audit_anchor`):
  取 `seq > 上一批 to_seq` 的可见前缀,在首条 `occurred_at >= 现在 − 60 秒` 前停止
  (0011:写入在同租户同种类的事务锁后分配序号,不能越过未成熟的低序号行),
  按 `seq` 排序规范化后求 `digest = SHA-256(prev_digest ‖ 规范化序列)`,
  写 `audit_anchors`;没有新行不写。
- **规范化序列**:每行取除 `seq` 外全部列,JSON 规范化(键排序、无空白、时间为 UTC 的 RFC 3339)后以
  `\\n` 连接。时间格式由事务内 `SET LOCAL timezone = 'UTC'` 固定,保证同一行两次序列化逐字节相同。
- **每日校验**(任务 `audit_verify`):重算全部未过期的锚定并核对链,结果写 `audit_integrity_checks`
  (只增);对每个租户写一行 `audit.anchor.daily`(字段 `tenant_id anchor_id anchored_until rows digest
  prev_digest`),日志按 14 §8.2 送到别的机器——数据库超级用户能同时改审计行和锚定表,异机副本是补救。
  不一致记 `mismatch` 并写 ERROR 日志 `audit.integrity.mismatch`(告警,15 V-21)。

调度(每 5 分钟、每天)由任务队列(P1-05)按 `anchor_tenant` / `verify_tenant` 调用;本模块只做一次。
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from datafoundation.clock import Clock
from datafoundation.store import Database, Row, Tx

log = logging.getLogger(__name__)

SETTLE = timedelta(seconds=60)  # 05 §10:给在途事务留出提交时间
# 锚定对象:日志种类 → 表名(两张表都有 tenant_id、seq、occurred_at,05 §10)。
TABLES = {"operation": "df.audit_log", "access": "df.access_log"}


def canonical_row(doc: str | dict[str, Any]) -> str:
    """一行的规范化 JSON(键排序、无空白)。`doc` 是 `to_jsonb(row) - 'seq'` 的结果。"""
    value = json.loads(doc) if isinstance(doc, str) else doc
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def chain_digest(prev: bytes | None, docs: list[str]) -> bytes:
    payload = "\n".join(canonical_row(d) for d in docs).encode("utf-8")
    return hashlib.sha256((prev or b"") + payload).digest()


@dataclass(frozen=True)
class Anchor:
    id: UUID
    from_seq: int
    to_seq: int
    row_count: int
    digest: bytes
    prev_digest: bytes | None


async def _batch(tx: Tx, table: str, tenant_id: UUID, from_seq: int, to_seq: int) -> list[Row]:
    return await tx.fetch(
        f"""SELECT t.seq, (to_jsonb(t) - 'seq')::text AS doc FROM {table} AS t
             WHERE t.tenant_id = $1 AND t.seq BETWEEN $2 AND $3 ORDER BY t.seq""",  # noqa: S608 -- 表名来自本模块常量
        tenant_id,
        from_seq,
        to_seq,
    )


async def anchor_tenant(
    db: Database, tenant_id: UUID, clock: Clock, log_kind: str = "operation"
) -> Anchor | None:
    """为一个租户的一种审计做一次锚定;没有新行返回 None。"""
    table = TABLES[log_kind]
    cutoff = clock.now() - SETTLE
    async with db.in_tenant(tenant_id) as tx:
        await tx.execute("SET LOCAL timezone = 'UTC'")
        # 同一租户同一审计同时只有一个锚定在算(多实例时),
        # 否则 UNIQUE (tenant_id, log_kind, to_seq) 冲突。
        await tx.execute(
            "SELECT pg_advisory_xact_lock(df.advisory_key($1))",
            f"audit_anchor:{tenant_id}:{log_kind}",
        )
        last = await tx.fetchrow(
            """SELECT to_seq, digest FROM df.audit_anchors
                WHERE tenant_id = $1 AND log_kind = $2 ORDER BY to_seq DESC LIMIT 1""",
            tenant_id,
            log_kind,
        )
        after = int(last["to_seq"]) if last else 0
        prev = bytes(last["digest"]) if last else None
        # Do not skip a committed but recent low-seq row even if a later
        # event has an older occurred_at (access logs record request start).
        # The migration's writer lock prevents a lower seq appearing later.
        rows = await tx.fetch(
            f"""WITH boundary AS (
                   SELECT min(seq) AS first_recent FROM {table}
                    WHERE tenant_id = $1 AND seq > $2 AND occurred_at >= $3
                 )
                 SELECT t.seq, (to_jsonb(t) - 'seq')::text AS doc
                   FROM {table} AS t CROSS JOIN boundary
                  WHERE t.tenant_id = $1 AND t.seq > $2
                    AND (boundary.first_recent IS NULL OR t.seq < boundary.first_recent)
                  ORDER BY t.seq""",  # noqa: S608 -- 表名来自本模块常量
            tenant_id,
            after,
            cutoff,
        )
        if not rows:
            return None
        digest = chain_digest(prev, [str(r["doc"]) for r in rows])
        anchor_id = await tx.fetchval(
            """INSERT INTO df.audit_anchors
                 (tenant_id, log_kind, from_seq, to_seq, row_count, digest, prev_digest)
               VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING id""",
            tenant_id,
            log_kind,
            int(rows[0]["seq"]),
            int(rows[-1]["seq"]),
            len(rows),
            digest,
            prev,
        )
    return Anchor(anchor_id, int(rows[0]["seq"]), int(rows[-1]["seq"]), len(rows), digest, prev)


@dataclass(frozen=True)
class VerifyResult:
    status: str  # ok / mismatch / error
    anchors_checked: int
    first_bad_anchor_id: UUID | None
    latest: Anchor | None


async def _verify_chain(
    tx: Tx, tenant_id: UUID, log_kind: str, since: datetime
) -> tuple[int, UUID | None, str, Anchor | None]:
    anchors = await tx.fetch(
        """SELECT id, from_seq, to_seq, row_count, digest, prev_digest, anchored_at
             FROM df.audit_anchors WHERE tenant_id = $1 AND log_kind = $2 ORDER BY to_seq""",
        tenant_id,
        log_kind,
    )
    checked = 0
    prev: bytes | None = None
    latest: Anchor | None = None
    for a in anchors:
        anchor = Anchor(
            a["id"],
            int(a["from_seq"]),
            int(a["to_seq"]),
            int(a["row_count"]),
            bytes(a["digest"]),
            bytes(a["prev_digest"]) if a["prev_digest"] is not None else None,
        )
        latest = anchor
        chain_ok = anchor.prev_digest == prev
        prev = anchor.digest
        # Digest links of retained historical anchor entries still matter;
        # only the underlying log rows may be legitimately outside retention.
        if not chain_ok:
            return checked, anchor.id, "mismatch", latest
        if a["anchored_at"] < since:  # 已过保留期的锚定只用来接链,不再重算(05 §10)
            continue
        checked += 1
        rows = await _batch(tx, TABLES[log_kind], tenant_id, anchor.from_seq, anchor.to_seq)
        docs = [str(r["doc"]) for r in rows]
        recomputed = chain_digest(anchor.prev_digest, docs)
        if len(rows) != anchor.row_count or recomputed != anchor.digest:
            return checked, anchor.id, "mismatch", latest
    # Pre-0011 writers could commit smaller seq values late. Those rows may
    # lie completely outside all published ranges; recomputing those ranges
    # alone cannot detect them. Do not flag rolled-back or other-tenant gaps.
    gap = await tx.fetchrow(
        "SELECT anchor_id, missing_seq FROM df.audit_anchor_gap($1, $2)",
        tenant_id,
        log_kind,
    )
    if gap is not None:
        log.error(
            "audit.integrity.uncovered_seq",
            extra={"tenant_id": str(tenant_id), "log_kind": log_kind, "seq": gap["missing_seq"]},
        )
        return checked, gap["anchor_id"], "mismatch", latest
    return checked, None, "ok", latest


async def verify_tenant(
    db: Database,
    tenant_id: UUID,
    clock: Clock,
    *,
    log_kind: str = "operation",
    retention_days: int = 400,
) -> VerifyResult:
    """每日校验一个租户的一种审计;写 `audit_integrity_checks` 与 `audit.anchor.daily` 日志行。"""
    since = clock.now() - timedelta(days=retention_days)
    async with db.in_tenant(tenant_id) as tx:
        await tx.execute("SET LOCAL timezone = 'UTC'")
        # PostgreSQL SQL errors abort the current transaction. Isolate the
        # verification reads so the error receipt can still be committed.
        await tx.execute("SAVEPOINT audit_verify")
        try:
            checked, bad, status, latest = await _verify_chain(tx, tenant_id, log_kind, since)
        except Exception:
            log.exception("audit.integrity.error", extra={"tenant_id": str(tenant_id)})
            await tx.execute("ROLLBACK TO SAVEPOINT audit_verify")
            checked, bad, status, latest = 0, None, "error", None
        await tx.execute("RELEASE SAVEPOINT audit_verify")
        await tx.execute(
            """INSERT INTO df.audit_integrity_checks
                 (tenant_id, status, anchors_checked, first_bad_anchor_id, detail)
               VALUES ($1, $2, $3, $4, $5::jsonb)""",
            tenant_id,
            status,
            checked,
            bad,
            json.dumps({"log_kind": log_kind}),
        )
    result = VerifyResult(status, checked, bad, latest)
    _log_daily(tenant_id, log_kind, result)
    return result


def _log_daily(tenant_id: UUID, log_kind: str, result: VerifyResult) -> None:
    latest = result.latest
    log.info(
        "audit.anchor.daily",
        extra={
            "tenant_id": str(tenant_id),
            "log_kind": log_kind,
            "anchor_id": str(latest.id) if latest else None,
            "anchored_until": latest.to_seq if latest else None,
            "rows": latest.row_count if latest else 0,
            "digest": latest.digest.hex() if latest else None,
            "prev_digest": latest.prev_digest.hex() if latest and latest.prev_digest else None,
            "status": result.status,
        },
    )
    if result.status != "ok":
        log.error(
            "audit.integrity.mismatch",
            extra={
                "tenant_id": str(tenant_id),
                "log_kind": log_kind,
                "first_bad_anchor_id": str(result.first_bad_anchor_id),
                "status": result.status,
            },
        )


async def tenant_ids(db: Database) -> list[UUID]:
    """后台循环用:全部租户(05 §1.5 特权函数 `list_tenants`)。"""
    async with db.platform() as tx:
        rows = await tx.fetch("SELECT id FROM df.list_tenants()")
    return [r["id"] for r in rows]
