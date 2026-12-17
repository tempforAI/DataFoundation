"""审计:访问审计、操作审计、只增不改。

规范见《07》《15》;模块职责以《02》§5.1 为准。

对外接口(P1-03):
- `audit.oplog.record(tx, tenant_id=, action=, actor=, ...)`:操作审计,与改动同一租户事务;
- `audit.anchor.anchor_tenant(db, tenant_id, clock)`:每 5 分钟一次的链式锚定(15 T-21);
- `audit.anchor.verify_tenant(db, tenant_id, clock)`:每日校验,写 `audit_integrity_checks` 与
  `audit.anchor.daily` 日志行;调度归任务队列(P1-05)。
"""
