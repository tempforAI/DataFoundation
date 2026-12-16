"""预装扩展(模拟「镜像构建时预装」):把 ducklake、httpfs 装进 work/extensions。

只需联网运行一次;之后的测试与会话一律关闭自动安装、自动加载,只从这个目录加载。
用法:python prepare.py
完全离线的做法(镜像构建机无网):事先拿到 <扩展名>.duckdb_extension 文件,执行
    INSTALL '<本地文件路径>'   -- extension_directory 指向镜像内目录
已实测可用,见 RESULT.md「扩展预装与离线加载」。
"""

from pathlib import Path

import duckdb

EXTENSION_DIR = Path(__file__).resolve().parent / "work" / "extensions"
EXTENSIONS = ("ducklake", "httpfs")


def main() -> None:
    EXTENSION_DIR.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(config={"extension_directory": str(EXTENSION_DIR)})
    for name in EXTENSIONS:
        con.execute(f"INSTALL {name}")
    rows = con.execute(
        "SELECT extension_name, extension_version, installed_from FROM duckdb_extensions() "
        f"WHERE extension_name IN {EXTENSIONS} ORDER BY 1"
    ).fetchall()
    print(f"duckdb {duckdb.__version__}")
    for name, version, source in rows:
        print(f"{name} {version} (from {source})")


if __name__ == "__main__":
    main()
