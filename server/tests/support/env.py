"""合规的最小环境变量集(14 §3.2),各用例在其上改一项造反例。

密钥每次随机生成;连接串缺省指向一个不会被连接的占位地址(纯配置用例不连库)。
"""

from __future__ import annotations

import base64
import os
import secrets


def random_key() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode()


def base_env(
    db_url: str = "postgresql://df_app:x@db.invalid:5432/df",
    admin_url: str = "postgresql://df_owner:x@db.invalid:5432/df",
    **overrides: str,
) -> dict[str, str]:
    env = {
        "DF_DEPLOY_MODE": "single",
        "DF_TIER": "1",
        "DF_PUBLIC_URL": "https://df.example.test",
        "DF_ZENS_URL": "https://zens.example.test",
        "DF_DB_URL": db_url,
        "DF_DB_ADMIN_URL": admin_url,
        "DF_MASTER_KEY": random_key(),
    }
    env.update(overrides)
    return env


def subprocess_env(env: dict[str, str]) -> dict[str, str]:
    """子进程环境:只带运行 Python 必需的项 + 给定的 DF_*;不带宿主上任何 ZENS_*。"""
    keep = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "PYTHONPATH")}
    return keep | env
