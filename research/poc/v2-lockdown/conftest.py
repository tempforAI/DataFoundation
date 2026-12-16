"""V2 实测夹具:预装扩展目录检查 + 每轮测试新建的租户湖仓。

湖仓建在 pytest 临时目录里,测试结束即丢;只有预装扩展放在 work/extensions(prepare.py 生成,已被仓库忽略)。
- a:本租户湖仓(查询会话只读挂载)
- b:另一租户湖仓(用于验证跨租户读不到)
- w:可写挂载用的湖仓(验证「允许目录可写」这条发现,不污染 a)
- ro:操作系统层只读的湖仓(验证只读挂载能兜住写文件)
"""

import os
import stat
from pathlib import Path

import duckdb
import pytest
from lockdown import Lake

HERE = Path(__file__).resolve().parent
EXTENSION_DIR = HERE / "work" / "extensions"


def _require_extensions() -> str:
    missing = [name for name in ("ducklake", "httpfs")
               if not list(EXTENSION_DIR.glob(f"v{duckdb.__version__}/*/{name}.duckdb_extension"))]
    if missing:
        raise RuntimeError(f"缺少预装扩展 {missing}:先运行 python prepare.py(需联网一次)")
    return str(EXTENSION_DIR)


def _make_lake(root: Path, name: str, ext_dir: str) -> Lake:
    data = root / name / "data"
    data.mkdir(parents=True)
    lake = Lake(catalog_path=str(root / name / "catalog.ducklake"), data_path=str(data) + "/")
    con = duckdb.connect(config={"extension_directory": ext_dir, "autoinstall_known_extensions": "false"})
    con.execute("LOAD ducklake")
    # 关掉小数据内联,保证真的落 Parquet 文件,才能测「直接读数据文件」。
    con.execute(f"ATTACH 'ducklake:{lake.catalog_path}' AS l (DATA_PATH '{lake.data_path}', DATA_INLINING_ROW_LIMIT 0)")
    con.execute(f"CREATE TABLE l.orders AS SELECT i AS order_id, 'tenant_{name}' AS tenant, i * 10 AS amount "
                "FROM range(1, 6) r(i)")
    con.close()
    return lake


def _set_writable(path: Path, writable: bool) -> None:
    for p in [path, *path.rglob("*")]:
        mode = p.stat().st_mode
        p.chmod(mode | stat.S_IWUSR if writable else mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


@pytest.fixture(scope="session")
def ext_dir() -> str:
    return _require_extensions()


@pytest.fixture(scope="session")
def lakes(tmp_path_factory, ext_dir):
    root = tmp_path_factory.mktemp("lakes")
    made = {name: _make_lake(root, name, ext_dir) for name in ("a", "b", "w", "ro")}
    _set_writable(root / "ro", False)
    yield made
    _set_writable(root / "ro", True)  # 恢复权限,便于 pytest 清理临时目录


@pytest.fixture
def locked(lakes, ext_dir):
    from lockdown import open_locked_session
    con = open_locked_session(lakes["a"], extension_directory=ext_dir)
    yield con
    con.close()


@pytest.fixture
def spill_dir(tmp_path):
    d = tmp_path / "spill"
    d.mkdir()
    return str(d)


def other_file(lakes) -> str:
    """另一租户湖仓里的一个真实 Parquet 文件。"""
    files = sorted(Path(lakes["b"].data_path).rglob("*.parquet"))
    assert files, "租户 b 湖仓应已落 Parquet 文件"
    return str(files[0])


def own_files_glob(lake: Lake) -> str:
    return os.path.join(lake.data_path, "**", "*.parquet")
