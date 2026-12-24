#!/usr/bin/env bash
# 密钥扫描(17 §2.1「密钥扫描」、00 §7 第 8 条;与主程序同一做法:docker 里跑固定版本的 gitleaks)。
#
# 扫两样东西,命中值一律脱敏(--redact):
#   1. git 历史:本仓库全部分支与标签(先做一份临时镜像克隆再扫,工作树目录的 .git 可能只是指向别处的文件)。
#   2. 工作区:已跟踪文件 + 未跟踪但没被 .gitignore 忽略的文件(即「可能被提交」的全部内容)。
#
# 误报按 gitleaks 的指纹登记在仓库根目录的 .gitleaksignore(每条上方写理由,变更走评审,16 §1.4 F4)。
# 测试用密钥一律现生成、用完即删,不入库(17 §4.1)。
#
# 用法:
#   scripts/scan-secrets.sh             gitleaks 扫历史 + 工作区(闸门用这个;没有 docker 即失败)
#   scripts/scan-secrets.sh --regex     无 docker 时的兜底:正则只扫工作区,不扫历史(不能代替闸门)
#   scripts/scan-secrets.sh --self-test 临时仓库里现生成一把私钥,断言两种方式都能抓到、干净样本零命中
#
# 退出码:0 无命中;1 有命中;2 环境或用法错误(闸门按失败处理)。

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GITLEAKS_IMAGE="zricethezav/gitleaks:v8.28.0"

die() {
  echo "scan-secrets: $*" >&2
  exit 2
}

have_docker() {
  command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1
}

# 把「可能被提交」的文件复制到 $2(保持相对路径)。
stage_worktree() {
  local repo="$1" dest="$2" f
  (
    cd "$repo"
    git -c core.quotepath=false ls-files -z --cached --others --exclude-standard |
      while IFS= read -r -d '' f; do
        [ -f "$f" ] && [ ! -L "$f" ] || continue
        mkdir -p "$dest/$(dirname "$f")"
        cp -p "$f" "$dest/$f"
      done
    if [ -f .gitleaksignore ]; then cp .gitleaksignore "$dest/"; fi
  )
}

gitleaks_scan() {
  # 返回 0 无命中、1 有命中;gitleaks 自身出错直接以 2 退出。
  local repo="$1" tmp rc found=0
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/df-secrets.XXXXXX")"
  # shellcheck disable=SC2064
  trap "rm -rf '$tmp'" EXIT

  echo "== gitleaks($GITLEAKS_IMAGE)扫描 git 历史(全部分支与标签)"
  git clone -q --mirror "$repo" "$tmp/history.git" || die "无法建立历史镜像"
  if [ -f "$repo/.gitleaksignore" ]; then cp "$repo/.gitleaksignore" "$tmp/history.git/"; fi
  rc=0
  docker run --rm -v "$tmp/history.git:/scan:ro" -w /scan "$GITLEAKS_IMAGE" \
    git . --log-opts=--all --redact --no-banner --no-color --log-level warn --verbose --exit-code 3 >"$tmp/history.out" 2>&1 || rc=$?
  cat "$tmp/history.out"
  case "$rc" in
    0) echo "  历史:无命中" ;;
    3) found=1 ;;
    *) die "gitleaks 历史扫描运行出错(退出码 $rc)" ;;
  esac

  echo "== gitleaks($GITLEAKS_IMAGE)扫描工作区(已跟踪 + 未忽略的新文件)"
  mkdir -p "$tmp/worktree"
  stage_worktree "$repo" "$tmp/worktree"
  rc=0
  docker run --rm -v "$tmp/worktree:/scan:ro" -w /scan "$GITLEAKS_IMAGE" \
    dir . --redact --no-banner --no-color --log-level warn --verbose --exit-code 3 >"$tmp/worktree.out" 2>&1 || rc=$?
  cat "$tmp/worktree.out"
  case "$rc" in
    0) echo "  工作区:无命中" ;;
    3) found=1 ;;
    *) die "gitleaks 工作区扫描运行出错(退出码 $rc)" ;;
  esac
  rm -rf "$tmp"
  trap - EXIT
  return "$found"
}

# ---------------------------------------------------------------- 正则兜底(只扫工作区)

# 规则名与扩展正则一一对应。私钥头拆成两段写,避免本脚本自己命中。
REGEX_NAMES=("私钥" "AWS 访问密钥" "GitHub 令牌" "sk- 前缀的模型 Key" "Slack 令牌" "配对码"
  "带引号的口令或密钥赋值" "env 风格的口令或密钥赋值")
REGEX_PATTERNS=(
  "-----BEGIN ([A-Z]+ )*PRIVATE"" KEY-----"
  'AKIA[0-9A-Z]{16}'
  '(gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})'
  'sk-[A-Za-z0-9_-]{24,}'
  'xox[abposr]-[A-Za-z0-9-]{10,}'
  'zp1_[a-z2-7]{32}'
  '(password|passwd|secret|token|api_?key)[A-Za-z0-9_]*["'"'"']?[[:space:]]*[:=][[:space:]]*["'"'"'][A-Za-z0-9+/_.=-]{12,}["'"'"']'
  '^[[:space:]]*(export[[:space:]]+)?[A-Z0-9_]*(PASSWORD|SECRET|TOKEN|API_KEY|MASTER_KEY)[A-Z0-9_]*=[A-Za-z0-9+/_.=-]{16,}[[:space:]]*$'
)

regex_scan() {
  local repo="$1" i hits found=0
  echo "== 正则兜底:只扫工作区(不扫 git 历史,不能代替闸门)"
  for i in "${!REGEX_PATTERNS[@]}"; do
    hits="$(cd "$repo" && git -c core.quotepath=false grep -I -n -E -i --untracked \
      -e "${REGEX_PATTERNS[$i]}" -- . ':!scripts/scan-secrets.sh' || true)"
    [ -n "$hits" ] || continue
    found=1
    # 只输出 路径:行号 与规则名,命中值整段不显示。
    printf '%s\n' "$hits" | awk -F: -v rule="${REGEX_NAMES[$i]}" '{ printf "  [%s] %s:%s\n", rule, $1, $2 }'
  done
  return "$found"
}

# ---------------------------------------------------------------- 自测

self_test() {
  local tmp rc out
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/df-secrets-selftest.XXXXXX")"
  # shellcheck disable=SC2064
  trap "rm -rf '$tmp'" RETURN
  git -C "$tmp" init -q
  git -C "$tmp" config user.email "selftest@example.invalid"
  git -C "$tmp" config user.name "selftest"
  echo "clean = 'nothing here'" >"$tmp/clean.py"
  git -C "$tmp" add clean.py
  git -C "$tmp" commit -q -m clean

  rc=0
  regex_scan "$tmp" >/dev/null || rc=$?
  [ "$rc" -eq 0 ] || { echo "自测失败:正则兜底在干净样本上误报" >&2; return 1; }

  # 现生成一把一次性私钥,只存在于临时目录。
  openssl genpkey -algorithm ed25519 -out "$tmp/leak.pem" 2>/dev/null || { echo "自测需要 openssl" >&2; return 2; }
  rc=0
  out="$(regex_scan "$tmp")" || rc=$?
  [ "$rc" -eq 1 ] && grep -q "leak.pem" <<<"$out" || { echo "自测失败:正则兜底没抓到工作区里的私钥" >&2; return 1; }
  if grep -q "PRIVATE"" KEY" <<<"$out"; then echo "自测失败:输出里出现了命中内容" >&2; return 1; fi

  if ! have_docker; then
    echo "自测:没有可用的 docker,gitleaks 部分无法验证(闸门按失败处理)" >&2
    return 2
  fi
  # 提交进历史后再从工作区删掉:只有历史扫描能抓到。
  git -C "$tmp" add leak.pem
  git -C "$tmp" commit -q -m leak
  git -C "$tmp" rm -q leak.pem
  git -C "$tmp" commit -q -m "remove leak"
  rc=0
  out="$(gitleaks_scan "$tmp" 2>&1)" || rc=$?
  [ "$rc" -eq 1 ] && grep -q "leak.pem" <<<"$out" || { echo "自测失败:gitleaks 没抓到历史里的私钥(rc=$rc)" >&2; return 1; }
  rc=0
  git -C "$tmp" reset -q --hard HEAD~2
  gitleaks_scan "$tmp" >/dev/null 2>&1 || rc=$?
  # reset 之后历史里仍有悬空提交,但 --mirror 克隆只带引用可达的提交,所以干净。
  [ "$rc" -eq 0 ] || { echo "自测失败:gitleaks 在干净样本上误报(rc=$rc)" >&2; return 1; }
  echo "scan-secrets 自测通过"
}

# ---------------------------------------------------------------- 主流程

case "${1:-}" in
  "")
    git -C "$ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1 || die "$ROOT 不是 git 仓库"
    have_docker || die "没有可用的 docker:闸门需要 gitleaks 扫描 git 历史(兜底见 --regex)"
    rc=0
    gitleaks_scan "$ROOT" || rc=$?
    if [ "$rc" -eq 0 ]; then
      echo "密钥扫描通过:git 历史与工作区均无疑似密钥。"
    else
      echo "密钥扫描失败:发现疑似密钥(值已脱敏)。删除并作废对应密钥;已进历史的需改写历史并轮换。" >&2
    fi
    exit "$rc"
    ;;
  --regex)
    rc=0
    regex_scan "$ROOT" || rc=$?
    [ "$rc" -eq 0 ] && echo "正则兜底:工作区无疑似密钥(git 历史未扫描)。"
    exit "$rc"
    ;;
  --self-test) self_test ;;
  *) die "用法:scripts/scan-secrets.sh [--regex | --self-test]" ;;
esac
