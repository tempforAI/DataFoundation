"""任务:任务队列(Postgres 表 `df_jobs`)、执行器、cron 调度、重试、租约、维护任务。

规范见《08》§8(§2.7 两种角色);表见《05》§2.3;模块职责以《02》§5.1 为准。

对外接口(P1-05):
- 入队(调用方自己的租户事务里,与业务写入同提交):
  `queue.enqueue(tx, tenant_id=, kind=, idempotency_key=, target_id=, payload=, run_at=|delay=,
  priority=, dedupe_key=, requested_by=, max_attempts=)` → 任务 id,幂等键或去重键冲突返回 None;
  载荷含口令、令牌类值抛 `queue.SecretInPayload`。
- 取消:`queue.cancel(tx, job_id)`、`queue.cancel_for_target(tx, target_id, kinds)`(定义停用或删除)。
- 处理函数:`registry.Registry.register(kind, handler, timeout=, followup=)`,`handler(ctx:
  JobContext)`
  返回摘要或 None;结论用 `errors.JobFailed` / `JobNotNeeded` / `JobRetry` 表达;
  `followup(tx, ctx, status)` 与终态同事务(排下一次、触发下游)。新包在 `runtime.build_registry`
  里登记。
- 执行:`executor.Executor`(认领 / 心跳 / 写回 / 退避 / 停机收尾);
  `runtime.Runtime(role="worker"|"embedded")`
  装配进 df-worker 主循环与 df-server 内嵌执行器。
- 调度:`schedule.validate_cron / next_fire / upcoming / business_zone`(422 码
  `schedule_cron_invalid`、
  `schedule_interval_too_short`);维护任务排程 `maintenance.PERIODIC / ensure_periodic /
  schedule_next`。
- 种类:`kinds.ALL_KINDS`、`kinds.EMBEDDED_KINDS`(08 §2.7 认领一行)、优先级常量。
"""
