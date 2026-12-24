"""任务队列的读写(08 §8.5–§8.8;05 §2.3 `df_jobs`、§1.5 `claim_job`/`release_host_jobs`)。

上游:各业务模块在**自己的业务事务里**调 `enqueue`(定义启用即排下一次、运行结束即触发下游——任务与
业务同提交、同回滚,08 §8.5 末);下游:`jobs.executor` 认领、续租、写回。

要点:
- 入队 `ON CONFLICT DO NOTHING`:同一幂等键(全表唯一)重复入队无效果;去重键在尚未认领的
  `pending` 里唯一(部分唯一索引),已有尚未认领的后继就合并;此前认领过的重试独立保留(08 §8.4、§8.7)。
  两种冲突都返回 `None`。
- 载荷只放编号与非机密参数(08 §8.5、主程序契约§15.1 第 6 条同口径):入队时按日志脱敏同一套规则
  (`logs.redact`:键名含 password/secret/token…、值像 JWT/私钥/连接串口令/云密钥)检查,
  命中即拒绝入队(`SecretInPayload`,编程错误,不该发生),守住 08:S-35。
- 认领是平台级操作(跨租户,`df.claim_job` 特权函数);认领之后的心跳、写回一律在该租户的租户事务里
  (RLS),条件都带 `locked_by`、认领时的 `attempts` 与有效租约,迟到的一方更新到 0 行
  (08 §8.6、主程序契约§15.3.1)。
- 时间一律取库时钟(`clock_timestamp()`):`claim_job` 用库时钟判断到期与租约,退避与续租用同一个钟,
  多机时钟漂移不影响判定。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from datafoundation.jobs.kinds import ALL_KINDS
from datafoundation.logs import redact, redact_text
from datafoundation.store import Database, Row, Tx

LEASE = timedelta(minutes=2)  # 08 §8.5 locked_until = 现在 + 2 分钟
MAX_ERROR_CHARS = 500  # 05 §2.3 last_error ≤ 500
DEFAULT_MAX_ATTEMPTS = 4  # 首次 + 3 次重试
EXHAUSTED_MESSAGE = "多次执行中断,已超过最大尝试次数"  # 08 §8.6 原文

_STILL_MINE = (
    "id = $1 AND locked_by = $2 AND attempts = $3 AND status = 'running' "
    "AND locked_until >= clock_timestamp()"
)


class SecretInPayload(ValueError):
    """载荷里有口令、令牌一类的值(08 §8.5「不含密钥、口令、令牌」)。消息不带值本身。"""


@dataclass(frozen=True)
class Job:
    """认领到的一条任务(05 §1.5:`claim_job` 只返回调度所需列)。"""

    id: UUID
    tenant_id: UUID
    kind: str
    target_id: UUID | None
    payload: Mapping[str, Any]
    attempts: int
    max_attempts: int
    locked_by: str

    @property
    def exhausted(self) -> bool:
        """反复崩溃(租约过期被重领)直到超过上限:认领后直接判 `failed`(08 §8.6 末条)。"""
        return self.attempts > self.max_attempts


def check_payload(payload: Mapping[str, Any]) -> None:
    """载荷与日志脱敏用同一套规则;脱敏前后不同 = 有不该进库的值。"""
    if redact(dict(payload)) != json.loads(json.dumps(payload, default=str)):
        raise SecretInPayload("任务载荷含口令、令牌或连接串一类的值(08 §8.5)")


def clean_error(text: str) -> str:
    """`last_error` 的写法(08 §8.5):脱敏、非法 UTF-8 替换、去空字符、截到 500 字。"""
    cleaned = text.encode("utf-8", "replace").decode("utf-8", "replace").replace("\x00", "")
    cleaned = redact_text(cleaned)
    return cleaned[:MAX_ERROR_CHARS]


async def enqueue(
    tx: Tx,
    *,
    tenant_id: UUID,
    kind: str,
    idempotency_key: str,
    target_id: UUID | None = None,
    payload: Mapping[str, Any] | None = None,
    run_at: datetime | None = None,
    delay: timedelta | None = None,
    priority: int = 0,
    dedupe_key: str | None = None,
    requested_by: UUID | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> UUID | None:
    """在调用方的租户事务里入队一条任务;幂等键或去重键冲突返回 `None`(不报错)。

    `run_at` 与 `delay` 至多给一个:都不给 = 立即(库时钟);`delay` 按库时钟往后推(上游触发的去抖,
    08 §8.4)。幂等键与去重键全表唯一、不分租户:键里没有全局唯一编号时必须带 `tenant_id`(08 §8.9 末)
    。
    """
    if kind not in ALL_KINDS:
        raise ValueError(f"未知任务种类:{kind}")
    if run_at is not None and delay is not None:
        raise ValueError("run_at 与 delay 只能给一个")
    body = dict(payload or {})
    check_payload(body)
    job_id: UUID | None = await tx.fetchval(
        """INSERT INTO df.df_jobs
             (tenant_id, kind, target_id, payload, run_at, priority, idempotency_key,
              dedupe_key, requested_by, max_attempts)
           VALUES ($1, $2, $3, $4::jsonb,
                   coalesce($5, clock_timestamp() + coalesce($6, interval '0')),
                   $7, $8, $9, $10, $11)
           ON CONFLICT DO NOTHING
           RETURNING id""",
        tenant_id,
        kind,
        target_id,
        json.dumps(body),
        run_at,
        delay,
        priority,
        idempotency_key,
        dedupe_key,
        requested_by,
        max_attempts,
    )
    return job_id


async def claim(
    db: Database, kinds: Sequence[str], tenant_limit: int, locked_by: str
) -> Job | None:
    """认领一条到期任务(08 §8.6);没有可认领的返回 `None`。

    条件全在 `df.claim_job` 里:种类在本进程可执行范围内、租户 `active`、到期的 `pending`
    或租约已过期
    的 `running`、该租户正在运行数 < 上限(软上限,并发认领时允许瞬时超出 1,08:S-31)。
    同去重键只允许一个有效租约。
    """
    async with db.platform() as tx:
        row = await tx.fetchrow(
            "SELECT * FROM df.claim_job($1::text[], $2, $3)", list(kinds), tenant_limit, locked_by
        )
    if row is None:
        return None
    return _job(row, locked_by)


def _job(row: Row, locked_by: str) -> Job:
    raw = row["payload"]
    payload = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    return Job(
        id=row["id"],
        tenant_id=row["tenant_id"],
        kind=str(row["kind"]),
        target_id=row["target_id"],
        payload=payload,
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        locked_by=locked_by,
    )


async def heartbeat(db: Database, job: Job) -> bool:
    """续租(08 §8.6);返回 False = 租约已丢(被他人重领或已被取消),调用方必须协作中止。"""
    async with db.in_tenant(job.tenant_id) as tx:
        status = await tx.execute(
            f"""UPDATE df.df_jobs
                   SET locked_until = clock_timestamp() + interval '2 minutes',
                       heartbeat_at = clock_timestamp(), updated_at = clock_timestamp()
                 WHERE {_STILL_MINE}""",  # noqa: S608 -- 条件是本模块常量
            job.id,
            job.locked_by,
            job.attempts,
        )
    return _updated(status)


async def finish(
    tx: Tx,
    job: Job,
    status: str,
    *,
    result: Mapping[str, Any] | None = None,
    error: str = "",
) -> bool:
    """写终态 `done` / `failed` / `canceled`;返回 False = 租约已丢,什么也没写(08 §8.6 写回)。"""
    if status not in ("done", "failed", "canceled"):
        raise ValueError(f"不是终态:{status}")
    outcome = await tx.execute(
        f"""UPDATE df.df_jobs
               SET status = $4, result = $5::jsonb, last_error = $6, locked_until = NULL,
                   finished_at = clock_timestamp(), updated_at = clock_timestamp()
             WHERE {_STILL_MINE}""",  # noqa: S608 -- 条件是本模块常量
        job.id,
        job.locked_by,
        job.attempts,
        status,
        json.dumps(dict(result)) if result is not None else None,
        clean_error(error),
    )
    return _updated(outcome)


async def retry_later(tx: Tx, job: Job, delay: timedelta, error: str) -> bool:
    """可重试失败:回 `pending`,`run_at` = 库时钟 + 退避(08 §8.7);返回 False = 租约已丢。"""
    outcome = await tx.execute(
        f"""UPDATE df.df_jobs
               SET status = 'pending', run_at = clock_timestamp() + $4::interval, last_error = $5,
                   locked_by = '', locked_until = NULL, updated_at = clock_timestamp()
             WHERE {_STILL_MINE}""",  # noqa: S608 -- 条件是本模块常量
        job.id,
        job.locked_by,
        job.attempts,
        delay,
        clean_error(error),
    )
    return _updated(outcome)


async def release_host(db: Database, host: str) -> int:
    """进程启动时放回本机遗留的 `running` 任务;有效租约且进程心跳新鲜的不动(08 §8.8)。"""
    async with db.platform() as tx:
        return int(await tx.fetchval("SELECT df.release_host_jobs($1)", host))


async def cancel(tx: Tx, job_id: UUID) -> bool:
    """取消一条未结束的任务(任务中心「取消」,12 §3.9;定义停用或删除,08 §8.2)。

    `pending` 直接置 `canceled`;`running` 也置 `canceled`——执行者下一次心跳或写回因条件带
    `status = 'running'` 而更新到 0 行,按「租约已丢」协作中止,不写结果。已是终态返回 False
    (页面据此给 409 `job_not_cancelable`)。
    """
    outcome = await tx.execute(
        """UPDATE df.df_jobs
              SET status = 'canceled', locked_until = NULL, finished_at = clock_timestamp(),
                  updated_at = clock_timestamp(), last_error = '已取消'
            WHERE id = $1 AND status IN ('pending', 'running')""",
        job_id,
    )
    return _updated(outcome)


async def cancel_for_target(tx: Tx, target_id: UUID, kinds: Sequence[str] | None = None) -> int:
    """定义停用或删除:其排队与运行中的任务一律 `canceled`(08 §8.2 末条)。返回取消条数。"""
    outcome = await tx.execute(
        """UPDATE df.df_jobs
              SET status = 'canceled', locked_until = NULL, finished_at = clock_timestamp(),
                  updated_at = clock_timestamp(), last_error = '定义已停用或删除'
            WHERE target_id = $1 AND status IN ('pending', 'running')
              AND ($2::text[] IS NULL OR kind = ANY ($2::text[]))""",
        target_id,
        list(kinds) if kinds is not None else None,
    )
    return _count(outcome)


def _count(status: str) -> int:
    # asyncpg 的命令状态如 "UPDATE 1"。
    return int(status.rsplit(" ", 1)[-1])


def _updated(status: str) -> bool:
    return _count(status) > 0
