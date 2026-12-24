#!/usr/bin/env bash
# 体量检查(17 §2.1「单文件体量」、00 §5.1;规则与主程序《技术方案》第六节第 1 条同口径)。
#
#   规则 1  已跟踪的手写源码(.py .ts .tsx .js .mjs)单文件 ≤ 800 行。
#           不计行数:测试文件(test_*.py、*_test.py、conftest.py、*.test.*、*.spec.*、tests/、e2e/ 目录)、
#           生成物(精确生成路径 web/src/api/schema.d.ts 与 generated/ 目录；仍受 1 MiB 文件大小上限)。
#   规则 2  任何已跟踪文件 ≤ 1 MiB(1048576 字节)。
#
# 只看已跟踪文件:新文件先 `git add` 再自查。超标时逐个列出并以退出码 1 结束;用法或环境错误退出码 2。
#
# 用法:
#   scripts/check-file-size.sh             检查本仓库
#   scripts/check-file-size.sh --self-test 在临时仓库里植入超标文件,断言两条规则都会报出

set -euo pipefail

MAX_LINES=800
MAX_BYTES=1048576

# 是否计入行数检查:手写源码且不是测试与生成物。
counts_lines() {
  local f="$1"
  case "$f" in
    *.py | *.ts | *.tsx | *.js | *.mjs) ;;
    *) return 1 ;;
  esac
  case "$f" in
    tests/* | */tests/* | e2e/* | */e2e/* | */generated/* | web/src/api/schema.d.ts) return 1 ;;
    test_*.py | */test_*.py | *_test.py | conftest.py | */conftest.py) return 1 ;;
    *.test.ts | *.test.tsx | *.test.js | *.test.mjs | *.spec.ts | *.spec.tsx) return 1 ;;
  esac
  return 0
}

check_repo() {
  local repo="$1" failed=0 files=0 sources=0 f bytes lines
  local too_long="" too_big=""
  cd "$repo"
  git rev-parse --is-inside-work-tree >/dev/null 2>&1 || {
    echo "check-file-size: $repo 不是 git 仓库" >&2
    return 2
  }
  while IFS= read -r -d '' f; do
    # 已删除但仍在索引里的文件、符号链接:没有可量的内容(符号链接由分离守卫 R3 检查)。
    [ -f "$f" ] && [ ! -L "$f" ] || continue
    files=$((files + 1))
    bytes=$(wc -c <"$f")
    if [ "$bytes" -gt "$MAX_BYTES" ]; then
      too_big+="  ${bytes} 字节  ${f}"$'\n'
    fi
    if counts_lines "$f"; then
      sources=$((sources + 1))
      # awk 计数:最后一行没有换行符时 wc -l 会少算一行。
      lines=$(awk 'END { print NR }' "$f")
      if [ "$lines" -gt "$MAX_LINES" ]; then
        too_long+="  ${lines} 行  ${f}"$'\n'
      fi
    fi
  done < <(git -c core.quotepath=false ls-files -z)

  echo "== 源码行数:${sources} 个手写源码文件(上限 ${MAX_LINES} 行)"
  if [ -n "$too_long" ]; then
    failed=1
    printf '%s' "$too_long"
    echo "  超标:按职责拆分文件(00 §5.1)。"
  else
    echo "  通过"
  fi
  echo "== 文件大小:${files} 个已跟踪文件(上限 1 MiB)"
  if [ -n "$too_big" ]; then
    failed=1
    printf '%s' "$too_big"
    echo "  超标:生成物、数据、大体积素材不入库(00 §7 第 8 条)。"
  else
    echo "  通过"
  fi
  return "$failed"
}

self_test() {
  local tmp rc out
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/df-size-selftest.XXXXXX")"
  trap 'rm -rf "$tmp"' RETURN
  git -C "$tmp" init -q
  mkdir -p "$tmp/server/datafoundation" "$tmp/server/tests" "$tmp/web/src/api"
  seq 1 801 | sed 's/^/x = /' >"$tmp/server/datafoundation/long.py"
  seq 1 900 | sed 's/^/x = /' >"$tmp/server/tests/test_long.py"     # 测试文件不计行数
  seq 1 900 | sed 's/^/declare const generated: number;/' >"$tmp/web/src/api/schema.d.ts" # 精确生成物路径
  seq 1 801 | sed 's/^/declare const manual: number;/' >"$tmp/web/src/manual.d.ts" # 手写声明仍计
  seq 1 800 | sed 's/^/let x = 1;/' >"$tmp/web/src/ok.ts"           # 恰好 800 行放行
  head -c 1048577 /dev/zero | tr '\0' 'a' >"$tmp/big.txt"
  git -C "$tmp" add -A
  rc=0
  out="$(check_repo "$tmp" 2>&1)" || rc=$?
  [ "$rc" -eq 1 ] || { echo "自测失败:植入超标后退出码应为 1,实际 $rc" >&2; return 1; }
  grep -q "801 行  server/datafoundation/long.py" <<<"$out" || { echo "自测失败:没抓到 801 行的源码" >&2; return 1; }
  grep -q "1048577 字节  big.txt" <<<"$out" || { echo "自测失败:没抓到超 1 MiB 的文件" >&2; return 1; }
  grep -q "801 行  web/src/manual.d.ts" <<<"$out" || { echo "自测失败:漏检手写声明" >&2; return 1; }
  if grep -q "test_long.py\|ok.ts\|api/schema.d.ts" <<<"$out"; then
    echo "自测失败:测试文件或恰好 800 行的文件被误报" >&2
    return 1
  fi
  git -C "$tmp" rm -q --cached big.txt server/datafoundation/long.py web/src/manual.d.ts
  rc=0
  check_repo "$tmp" >/dev/null 2>&1 || rc=$?
  [ "$rc" -eq 0 ] || { echo "自测失败:干净样本应通过" >&2; return 1; }
  echo "check-file-size 自测通过"
}

case "${1:-}" in
  "") check_repo "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)" ;;
  --self-test) self_test ;;
  *)
    echo "用法:scripts/check-file-size.sh [--self-test]" >&2
    exit 2
    ;;
esac
