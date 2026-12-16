"""扩展离线预装验证(在 Linux 容器里跑,见 README):

  install 模式(有网):把 postgres / mysql / ducklake 装进指定目录 —— 相当于镜像构建阶段预装。
  offline 模式(docker --network none):关自动安装/自动加载,只从该目录 LOAD;
               再尝试 INSTALL 一个没预装的扩展,预期失败,证明运行期确实断网、且 INSTALL 需要联网。
"""

from __future__ import annotations

import json
import sys

import duckdb

EXTS = ("postgres", "mysql", "ducklake")


def main(mode: str, ext_dir: str) -> dict:
    con = duckdb.connect(config={"extension_directory": ext_dir,
                                 "autoinstall_known_extensions": False,
                                 "autoload_known_extensions": False})
    out: dict = {"mode": mode, "platform": con.execute("PRAGMA platform").fetchone()[0]}
    if mode == "install":
        for e in EXTS:
            con.execute(f"INSTALL {e}")
        out["installed"] = list(EXTS)
        return out
    for e in EXTS:
        con.execute(f"LOAD {e}")
    out["loaded_offline"] = [r[0] for r in con.execute(
        "SELECT extension_name FROM duckdb_extensions() WHERE loaded AND install_mode = 'REPOSITORY'").fetchall()]
    try:
        con.execute("INSTALL excel")
        out["install_without_network"] = "意外成功"
    except duckdb.Error as e:
        out["install_without_network"] = f"失败(符合预期):{type(e).__name__}"
    return out


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1], sys.argv[2]), ensure_ascii=False))
