"""元数据存储:数据库访问、迁移、租户隔离(RLS)。

规范见《05》;模块职责以《02》§5.1 为准。

元数据库连接(连接池、单连接)只在本包构造,且只用 `DF_DB_URL`(16:SEP-2.2;迁移与核对用属主账号
`DF_DB_ADMIN_URL`,05 §1.7)。对外接口:

- `Database.open(dsn, ...)` → 连接池;`db.in_tenant(tenant_id)` 租户事务;`db.platform()` 平台事务;
- `Tx.execute/fetch/fetchrow/fetchval/executemany`;驱动异常换成 `store.errors` 的类型;
- `migrate.migrate/verify/wait_until_current/load_migrations`;
- `selfcheck.check_connection`(16 §4.3 第 2、3 条);
- `sealing.seal/unseal/ensure_master_key_canary`(15 §4.3)。
"""

from datafoundation.store.db import Database, Row, Tx
from datafoundation.store.errors import (
    CheckViolation,
    DatabaseUnavailable,
    ForeignKeyViolation,
    InsufficientPrivilege,
    StoreError,
    TenantContextMissing,
    UniqueViolation,
)

__all__ = [
    "CheckViolation",
    "Database",
    "DatabaseUnavailable",
    "ForeignKeyViolation",
    "InsufficientPrivilege",
    "Row",
    "StoreError",
    "TenantContextMissing",
    "Tx",
    "UniqueViolation",
]
