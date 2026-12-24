"""在子进程里走完整的启动校验(`startup.boot`),但不起 HTTP 服务:放行用例用它证明「能正常启动」。

数据目录按 14 §2.2 的形态造在临时目录里:df-server 的 lake/ files/ 不可写(0500,代替只读挂载)。
root 不受权限位约束,所以以 root 跑测试时子进程在导入完成后降到 nobody(目录属主也给 nobody)。
扩展目录按锁文件造一个假扩展(第 11 条只核对名单与摘要)。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from datafoundation.startup import EXTENSION_LOCK_NAME, duckdb_version, extension_platform
from tests.support.env import subprocess_env
from tests.support.proc import SERVER_ROOT, Outcome

NOBODY = 65534

_CODE = """
import asyncio, os, sys
from pathlib import Path
from datafoundation.config import Role
from datafoundation.startup import StartupFailed, boot
role = Role[sys.argv[1].upper()]
uid = int(sys.argv[4])
if uid >= 0:
    os.setgid(uid); os.setuid(uid)

async def main() -> None:
    booted = await boot(os.environ, role, data_root=Path(sys.argv[2]), ext_dir=Path(sys.argv[3]))
    await booted.db.close()

try:
    asyncio.run(main())
except StartupFailed as exc:
    print("\\n".join(exc.lines), file=sys.stderr)
    sys.exit(exc.exit_code)
print("booted")
"""


@contextmanager
def boot_dirs() -> Iterator[tuple[Path, Path, int]]:
    base = Path(tempfile.mkdtemp())
    uid = NOBODY if os.geteuid() == 0 else -1
    try:
        base.chmod(0o755)
        data = base / "data"
        for name in ("lake", "files", "incoming", "tmp/worker"):
            (data / name).mkdir(parents=True)
        ext = base / "ext"
        found = ext / f"v{duckdb_version()}" / extension_platform()
        found.mkdir(parents=True)
        (found / "ducklake.duckdb_extension").write_bytes(b"ext")
        digest = hashlib.sha256(b"ext").hexdigest()
        (ext / EXTENSION_LOCK_NAME).write_text(f"ducklake abc {digest} MIT\n", encoding="utf-8")
        for path in [data, *data.rglob("*")]:
            path.chmod(0o755)
            if uid >= 0:
                os.chown(path, uid, uid)
        yield data, ext, uid
    finally:
        shutil.rmtree(base, ignore_errors=True)


def run_boot(role: str, env: dict[str, str], timeout: float = 120) -> Outcome:
    with boot_dirs() as (data, ext, uid):
        lake_mode = 0o500 if role == "server" else 0o755
        for name in ("lake", "files"):
            (data / name).chmod(lake_mode)
        done = subprocess.run(  # noqa: S603 — 固定解释器与固定代码
            [sys.executable, "-c", _CODE, role, str(data), str(ext), str(uid)],
            # 降权后读不了 root 的家目录(驱动会找 ~/.postgresql 下的证书与口令文件),换成临时目录
            env=subprocess_env(env) | {"HOME": str(data.parent)},
            cwd=SERVER_ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        for name in ("lake", "files"):
            (data / name).chmod(0o755)
    return Outcome(done.returncode, done.stdout, done.stderr)
