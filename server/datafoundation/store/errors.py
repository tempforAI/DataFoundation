"""元数据库异常(驱动无关)。store 之外的模块只认这些类型,不导入驱动(架构守卫 `pg-connect`)。

异常文本可能带连接串、主机名或口令(15 §6.1「连接串」一行、V4 实测),所以这里的消息只给类别;
原始异常挂在 `__cause__` 上,写日志时由 `datafoundation.logs` 的过滤器脱敏。
"""

from __future__ import annotations

import asyncpg


class StoreError(Exception):
    """元数据库操作失败的基类。`sqlstate` 为 Postgres 错误码(没有时为空串)。"""

    def __init__(self, message: str, sqlstate: str = "") -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


class DatabaseUnavailable(StoreError):
    """连不上元数据库、连接中断、认证失败(14 §3.6 第 7 条 `db_unreachable`)。"""


class UniqueViolation(StoreError):
    pass


class ForeignKeyViolation(StoreError):
    pass


class CheckViolation(StoreError):
    pass


class InsufficientPrivilege(StoreError):
    """权限不足,含行级安全 WITH CHECK 拒绝(42501)。"""


class TenantContextMissing(StoreError):
    """未设租户上下文就查租户表(05 §11 检查 d:未识别的配置参数或空串转 uuid 失败)。"""


_BY_STATE: dict[str, type[StoreError]] = {
    "23505": UniqueViolation,
    "23503": ForeignKeyViolation,
    "23514": CheckViolation,
    "42501": InsufficientPrivilege,
    "42704": TenantContextMissing,  # unrecognized configuration parameter "app.tenant_id"
    "22P02": TenantContextMissing,  # invalid input syntax for type uuid: ""
}


def translate(exc: BaseException) -> BaseException:
    """把驱动异常换成本模块的类型;不是驱动异常的原样返回。"""
    if isinstance(exc, StoreError):
        return exc
    if isinstance(exc, asyncpg.PostgresError):
        state = str(getattr(exc, "sqlstate", "") or "")
        if state.startswith("08") or state in ("28P01", "28000", "3D000", "57P01", "57P03"):
            return DatabaseUnavailable("元数据库不可用", state)
        cls = _BY_STATE.get(state, StoreError)
        text = str(exc)
        if cls is TenantContextMissing and not ("app.tenant_id" in text or 'uuid: ""' in text):
            cls = StoreError
        return cls(f"元数据库操作失败({state})", state)
    if isinstance(exc, OSError | asyncpg.InterfaceError | TimeoutError):
        return DatabaseUnavailable("元数据库不可用")
    return exc
