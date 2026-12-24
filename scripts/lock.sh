#!/usr/bin/env bash
# 重新生成 Python 依赖锁文件(带哈希)。只在依赖声明变化时手动执行,产物入库并经评审。
#
# 依据:14 §2.1(镜像构建 `pip install --require-hashes -r server/requirements.lock`)、15 T-17(锁文件带哈希)、
# 00 §5.3(新增依赖先过许可证政策)。生成后必须再跑 `python3 scripts/check_versions.py` 与
# `python3 scripts/check_licenses.py`。
#
#   server/requirements.lock      产品依赖(进镜像)
#   server/requirements-dev.lock  产品 + 开发与测试依赖(本机闸门用;开发依赖按 18 K-10 单列登记)
#
# 两份锁都按 Linux x86_64 + CPython 3.12 解析(目标机为 x86,14 §2.1「平台」)。
#
# 用法:scripts/lock.sh

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UV="${UV:-uv}"
command -v "$UV" >/dev/null 2>&1 || { echo "lock: 找不到 uv(可用环境变量 UV 指定)" >&2; exit 2; }

cd "$ROOT/server"
common=(--python-version 3.12 --python-platform x86_64-manylinux_2_28 --generate-hashes
        --no-header --quiet)
"$UV" pip compile "${common[@]}" pyproject.toml -o requirements.lock
"$UV" pip compile "${common[@]}" --extra dev pyproject.toml -o requirements-dev.lock
echo "lock: 已更新 server/requirements.lock 与 server/requirements-dev.lock"
