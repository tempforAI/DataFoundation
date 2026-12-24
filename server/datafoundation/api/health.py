"""健康检查 `/healthz`、`/readyz`(14 §8.1;12 §1.1 第 1 条:无鉴权)。

- `/healthz`:进程能响应即 200 `{"status":"ok"}`,**不访问任何依赖**。
- `/readyz`:元数据库可连且迁移到位、主密钥金丝雀能解开、数据子目录与只读挂载、扩展目录与锁文件一致;
  **不探主程序、不探客户系统**。任一项不过 503 `status = not_ready`,该项写失败类别。
  响应里不出现地址、库名、路径(15 T-10)。
  各项由 `ReadinessProbe` 提供(实现见 `datafoundation.startup`)。
- `/zens/v1/health`(03 §13.6)归对接层 P1-06。
"""

from __future__ import annotations

from typing import Any, Protocol

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import datafoundation

CHECK_NAMES = ("database", "migrations", "master_key", "data_dirs", "extensions")


class ReadinessProbe(Protocol):
    async def checks(self) -> dict[str, str]:
        """每项 "ok" 或失败类别(如 `db_unreachable`、`pending`、`master_key_mismatch`)。"""
        ...

    async def paired(self) -> bool: ...

    async def warnings(self) -> list[str]: ...


router = APIRouter()


@router.get("/healthz", include_in_schema=False)
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz", include_in_schema=False)
async def readyz(request: Request) -> JSONResponse:
    probe: ReadinessProbe = request.app.state.readiness
    checks = await probe.checks()
    ready = all(checks.get(name) == "ok" for name in CHECK_NAMES)
    body: dict[str, Any] = {
        "status": "ready" if ready else "not_ready",
        "version": datafoundation.__version__,
        "checks": {name: checks.get(name, "unknown") for name in CHECK_NAMES},
        "paired": await probe.paired() if checks.get("database") == "ok" else False,
        "warnings": sorted(set(await probe.warnings())),
    }
    return JSONResponse(body, status_code=200 if ready else 503)
