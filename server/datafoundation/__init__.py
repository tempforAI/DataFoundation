"""数据基座服务端:df-server、df-worker、df-admin 共用的 Python 包。

模块划分以《02》§5.1 为准(16 个子包,各模块内部结构以对应分册的「包结构」为准,如 06 §1.4)。
模块边界由 `server/tests/arch/` 的架构守卫守住(17 §2.1「架构守卫」)。
"""

__version__ = "0.1.0"  # 与 pyproject.toml [project].version 一致(tests/test_version.py 守住)
