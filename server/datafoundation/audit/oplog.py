"""操作审计写入(05 §10 `audit_log`;07 §26;15 §4.4、T-21)。

- 与被审计的改动写在**同一个租户事务**里(调用方传入 `Tx`),改动回滚则审计一起回滚,
  审计写不进则改动也不提交。
- `audit_log` 对应用角色只增(只有 INSERT、SELECT,05-05);本模块没有任何改、删接口。
- 凭证类字段只记「已修改」(15 §4.4):`before`/`after`/`detail` 里键名命中敏感词的值统一替换。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from datafoundation.logs import SENSITIVE_KEYS
from datafoundation.store import Tx

CHANGED = "(已修改)"
ACTOR_KINDS = ("member", "app", "system", "operator")


@dataclass(frozen=True)
class Actor:
    kind: str  # member / app / system / operator
    id: str = ""
    name: str = ""


SYSTEM = Actor("system")


def scrub(value: Any, key: str = "") -> Any:
    """把凭证类键的值换成「已修改」;结构保留,方便看出哪个槽位变了。"""
    if key and any(word in key.lower() for word in SENSITIVE_KEYS):
        return CHANGED
    if isinstance(value, Mapping):
        return {str(k): scrub(v, str(k)) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [scrub(v) for v in value]
    return value


def _json(value: Mapping[str, Any] | None) -> str | None:
    if value is None:
        return None
    return json.dumps(scrub(value), ensure_ascii=False, default=str, sort_keys=True)


async def record(
    tx: Tx,
    *,
    tenant_id: UUID,
    action: str,
    actor: Actor,
    target_type: str = "",
    target_id: str = "",
    target_name: str = "",
    before: Mapping[str, Any] | None = None,
    after: Mapping[str, Any] | None = None,
    detail: Mapping[str, Any] | None = None,
    outcome: str = "ok",
    request_id: UUID | None = None,
    client_ip: str | None = None,
) -> UUID:
    """写一条操作审计,返回其 id。`tx` 必须是 `db.in_tenant(tenant_id)` 的事务。"""
    if actor.kind not in ACTOR_KINDS:
        raise ValueError(f"未知的审计主体类型 {actor.kind}")
    audit_id = await tx.fetchval(
        """INSERT INTO df.audit_log
             (tenant_id, actor_kind, actor_id, actor_name, action, target_type, target_id,
              target_name, before, after, detail, outcome, request_id, client_ip)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10::jsonb, $11::jsonb, $12, $13,
                   $14::inet)
           RETURNING id""",
        tenant_id,
        actor.kind,
        actor.id,
        actor.name,
        action,
        target_type,
        target_id,
        target_name,
        _json(before),
        _json(after),
        _json(detail),
        outcome,
        request_id,
        client_ip,
    )
    if not isinstance(audit_id, UUID):
        raise RuntimeError("审计写入没有返回 id")
    return audit_id
