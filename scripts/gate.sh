#!/usr/bin/env bash
# 数据基座本机闸门(00 §6.1;17 §1.3、§2;17-01)。
#
#   scripts/gate.sh commit          每次提交:17 §2 标 C 的全部内容(L0 L1 L2 L3 L5 L8 文档)
#   scripts/gate.sh phase <0-4>     期闸门:commit 全部 + L2 全量 + 期闸门专项(R5、D8、SBOM、L4 …),写闸门报告
#   scripts/gate.sh release         发版前:phase 的自动部分 + 许可证 --release(待批即失败)+ 依赖漏洞扫描
#   scripts/gate.sh setup           按锁文件建 server/.venv 与 web/node_modules(新检出第一次用)
#   scripts/gate.sh self-test       逐个跑闸门脚本的自测
#
# 规则(17 §1.1、§8.1):任一步失败整体退出码非 0;每层打印通过、失败、跳过数;
# 环境缺件(没有 venv、没有 docker、没有 contract-tests)一律判失败,不跳过;测试全部以 DF_TEST_GATE=1 跑,
# 跳过的用例在 pytest 里已改判失败。日志在被忽略的 .gate-out/ 下,终端只打印失败步骤的日志尾部。
# 可调:DF_GATE_LIVE=all(L2 跑全部 live 用例);DF_GATE_KEEP_DEPS=1(结束后不拆本轮隔离测试依赖);
#       DF_ZENS_DIR=<主程序只读检出>(期闸门的 R5、D8 必需)。
# L2 每轮使用独占的随机 Compose 项目与口令目录;不接管显式 DF_TEST_DEPS_PROJECT 指定的项目。
# 若需手工起停固定项目,仍可独立使用 scripts/test-deps.sh。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$ROOT/.gate-out"
LOGS="$OUT/logs"
VENV="$ROOT/server/.venv"
PY="$VENV/bin/python"
export DF_TEST_GATE=1
export PYTHONDONTWRITEBYTECODE=1

declare -A PASS=() FAIL=() SKIP=() NOTE=()
LAYER_ORDER=()
STEP_NO=0
FAILED_STEPS=()
DEPS_OWNED=0
DEPS_DIR=""
DEPS_SCRIPT=""
DEPS_PROJECT=""

layer() {
  local id="$1"
  LAYER_ORDER+=("$id")
  PASS[$id]=0 FAIL[$id]=0 SKIP[$id]=0 NOTE[$id]=""
  printf '\n== %s\n' "$2"
}

note() { NOTE[$1]="${NOTE[$1]:+${NOTE[$1]};}$2"; }

# 从日志里累加最终 skipped 与原跳过转换数;原 summary/vitest 累加规则不变。
# 旧 summary 可无补充行;每条新补充行只可使用前一条完整 pytest summary 一次。
count_skips() {
  local id="$1" log="$2" n
  if ! n="$(awk '
    /DF-PYTEST-SUMMARY/ {
      summary_available = (NF == 8 && $1 == "DF-PYTEST-SUMMARY" &&
          $2 ~ /^passed=[0-9]+$/ && $3 ~ /^failed=[0-9]+$/ &&
          $4 ~ /^skipped=[0-9]+$/ && $5 ~ /^errors=[0-9]+$/ &&
          $6 ~ /^xfailed=[0-9]+$/ && $7 ~ /^xpassed=[0-9]+$/ &&
          $8 ~ /^gate=[01]$/)
    }
    /DF-PYTEST-SUMMARY/ { for (i = 1; i <= NF; i++) if ($i ~ /^skipped=/) { split($i, kv, "="); s += kv[2] } }
    /Tests +[0-9]/ && / skipped/ { for (i = 2; i <= NF; i++) if ($i ~ /^skipped/) s += $(i - 1) }
    /^DF-PYTEST-ORIGINAL-SKIPS([[:space:]]|$)/ {
      original_lines++
      if (!summary_available || $0 !~ /^DF-PYTEST-ORIGINAL-SKIPS converted=[0-9]+$/) {
        invalid = 1
      } else {
        split($2, kv, "=")
        converted += kv[2]
      }
      summary_available = 0
    }
    END {
      if (invalid) exit 2
      if (original_lines) {
        total = s + converted
        if (s < 0 || s != int(s) || total > 2147483647) exit 2
        printf "%.0f\n", total
      } else {
        print s + 0
      }
    }' "$log")"; then
    echo "pytest 原跳过补充汇总未配对、重复或格式错误" >>"$log"
    return 1
  fi
  SKIP[$id]=$((SKIP[$id] + n))
  [[ $n -eq 0 ]]
}

# step <层> <名称> <命令…>:在仓库根目录执行,输出进日志;失败打印日志尾部。
step() {
  local id="$1" name="$2"
  shift 2
  STEP_NO=$((STEP_NO + 1))
  local log
  log="$LOGS/$(printf '%02d' "$STEP_NO")-$id.log"
  local started=$SECONDS
  (cd "$ROOT" && "$@") >"$log" 2>&1
  local rc=$?
  if ! count_skips "$id" "$log"; then
    [[ $rc -eq 0 ]] && rc=1
    echo "跳过数非零:闸门不接受跳过(17 §8.1)" >>"$log"
  fi
  local took=$((SECONDS - started))
  if [[ $rc -eq 0 ]]; then
    PASS[$id]=$((PASS[$id] + 1))
    printf '  通过  %-44s %4ss\n' "$name" "$took"
  else
    FAIL[$id]=$((FAIL[$id] + 1))
    FAILED_STEPS+=("$id $name(日志 ${log#"$ROOT"/})")
    printf '  失败  %-44s %4ss  退出码 %s\n' "$name" "$took" "$rc"
    tail -n 40 "$log" | sed 's/^/        | /'
  fi
}

# 前置条件不满足:记一次失败(不是跳过)。
missing() {
  local id="$1" name="$2" why="$3"
  FAIL[$id]=$((FAIL[$id] + 1))
  FAILED_STEPS+=("$id $name:$why")
  printf '  失败  %-44s 缺前置条件:%s\n' "$name" "$why"
}

need_python() {
  [[ -x "$PY" ]] || { missing "$1" "$2" "没有 server/.venv,先运行 scripts/gate.sh setup"; return 1; }
}

need_node() {
  [[ -d "$ROOT/web/node_modules" ]] || { missing "$1" "$2" "没有 web/node_modules,先运行 scripts/gate.sh setup"; return 1; }
}

base_ref() { git -C "$ROOT" merge-base HEAD main 2>/dev/null || git -C "$ROOT" rev-parse HEAD; }

changed_files() {
  local base
  base="$(base_ref)"
  {
    git -C "$ROOT" -c core.quotepath=false diff --name-only "$base"
    git -C "$ROOT" -c core.quotepath=false ls-files --others --exclude-standard
  } | sort -u
}

# ---------------------------------------------------------------- 各层

run_l0() {
  layer L0 "L0 静态(17 §2.1)"
  if need_python L0 "ruff、mypy"; then
    step L0 "ruff format --check(server、scripts)" "$VENV/bin/ruff" format --check server scripts
    step L0 "ruff check(server、scripts)" "$VENV/bin/ruff" check server scripts
    step L0 "mypy(server)" bash -c 'cd server && .venv/bin/mypy'
    step L0 "架构守卫(server/tests/arch)" bash -c 'cd server && .venv/bin/pytest -q -p no:cacheprovider tests/arch'
  fi
  if need_node L0 "前端 lint、类型、构建"; then
    step L0 "web lint(eslint + arch-check 自测与检查)" bash -c 'cd web && npm run -s lint'
    step L0 "web typecheck" bash -c 'cd web && npm run -s typecheck'
    step L0 "web build" bash -c 'cd web && npm run -s build'
    if [[ -x "$PY" ]]; then
      step L0 "web api:check(接口类型最新)" bash -c 'cd web && npm run -s api:check'
    fi
  fi
  if [[ -x "$PY" ]]; then
    step L0 "许可证扫描 check_licenses" python3 scripts/check_licenses.py --sbom "$OUT/sbom.json"
    step L0 "版本锁 check_versions" python3 scripts/check_versions.py
  fi
  step L0 "密钥扫描自测(植入私钥必被抓)" scripts/scan-secrets.sh --self-test
  step L0 "密钥扫描(git 历史 + 工作区)" scripts/scan-secrets.sh
  step L0 "单文件体量 check-file-size" scripts/check-file-size.sh
  step L0 "分离守卫 R1–R4 check_separation all" python3 scripts/check_separation.py all
  step L0 "部署分离 D1–D7 check_deploy_separation" python3 scripts/check_deploy_separation.py
  step L0 "环境变量 check_env" python3 scripts/check_env.py
}

run_l1() {
  layer L1 "L1 单元(17 §2.2)"
  if need_python L1 "pytest -m 'not live'"; then
    step L1 "pytest -m 'not live'(含覆盖率)" bash -c \
      'cd server && rm -f .coverage && .venv/bin/coverage run -m pytest -q -p no:cacheprovider -m "not live" \
       && .venv/bin/coverage json -q -o ../.gate-out/coverage.json'
    step L1 "覆盖率门槛 check_coverage" bash -c \
      'set -o pipefail; python3 scripts/check_coverage.py .gate-out/coverage.json | tee .gate-out/coverage.txt'
  fi
  if need_node L1 "npm test"; then
    step L1 "web npm test(vitest)" bash -c 'cd web && npm test --silent'
  fi
}

# 改动 → 受影响的 live 用例(17 §2.3「映射表随 gate.sh 维护」)。
# 约定:模块 X 的集成用例放 server/tests/live/X/;依赖容器冒烟 test_test_deps.py 每次都跑。
live_targets() {
  if [[ "${DF_GATE_LIVE:-}" == "all" || "${1:-}" == "all" ]]; then
    echo "tests/live"
    return
  fi
  local targets=("tests/live/test_test_deps.py") file pkg
  while IFS= read -r file; do
    case "$file" in
      deploy/docker-compose.test-deps.yml | scripts/test-deps.sh | scripts/gate.sh | server/tests/conftest.py | \
        server/tests/support/* | server/pyproject.toml | server/requirements*.lock | server/migrations/*)
        echo "tests/live"
        return
        ;;
      server/datafoundation/*/*)
        pkg="${file#server/datafoundation/}"
        pkg="${pkg%%/*}"
        [[ -d "$ROOT/server/tests/live/$pkg" ]] && targets+=("tests/live/$pkg")
        ;;
      server/tests/live/*/*)
        pkg="${file#server/tests/live/}"
        targets+=("tests/live/${pkg%%/*}")
        ;;
      # 测试设施(P1-04):桩、数据生成器、故障代理各自的 live 用例
      server/tests/stubs/*) targets+=("tests/live/stubs") ;;
      server/tests/fixtures/*) targets+=("tests/live/fixtures") ;;
      scripts/drill/*) [[ -d "$ROOT/server/tests/live/drill" ]] && targets+=("tests/live/drill") ;;
    esac
  done < <(changed_files)
  printf '%s\n' "${targets[@]}" | sort -u | paste -sd' ' -
}

# 只接管一个本轮新分配、且容器/网络/卷均明确不存在的随机项目。
# 某个查询失败也是无法证明所有权,不得据此启动或清理。
empty_deps_project() {
  local filter="label=com.docker.compose.project=$DEPS_PROJECT" ids
  ids="$(docker ps -aq --filter "$filter")" || return 2
  [[ -z "$ids" ]] || return 1
  ids="$(docker network ls -q --filter "$filter")" || return 2
  [[ -z "$ids" ]] || return 1
  ids="$(docker volume ls -q --filter "$filter")" || return 2
  [[ -z "$ids" ]]
}

deps_up() {
  if ! command -v docker >/dev/null 2>&1; then
    missing L2 "测试依赖容器" "本机没有 docker(17 §2.3:闸门模式下 live 用例不能跳过)"
    return 1
  fi
  # 显式固定名可能被其他检出或手工调用并发创建;当前脚本没有跨调用的所有权锁。
  if [[ -n "${DF_TEST_DEPS_PROJECT:-}" ]]; then
    missing L2 "测试依赖容器" "闸门不接管显式 DF_TEST_DEPS_PROJECT;请 unset 后用本轮独占项目"
    return 1
  fi
  # 固定 .test-deps.env/.urls 路径随 test-deps.sh 的检出目录而定,因此复制脚本和编排到精确隔离目录。
  # 不覆盖用户或另一轮闸门的根目录文件;mktemp 创建私有目录,即使 KEEP_DEPS 也不会泄露口令。
  DEPS_DIR="$(mktemp -d "$OUT/test-deps.XXXXXXXXXXXX")" || {
    missing L2 "测试依赖容器" "无法创建隔离目录"
    return 1
  }
  DEPS_SCRIPT="$DEPS_DIR/scripts/test-deps.sh"
  local digest
  if ! digest="$(printf '%s' "$DEPS_DIR" | sha256sum | cut -c1-24)" \
    || [[ ! "$digest" =~ ^[0-9a-f]{24}$ ]]; then
    missing L2 "测试依赖容器" "无法生成独占 Compose 项目标识"
    return 1
  fi
  DEPS_PROJECT="df-gate-$digest"
  if ! mkdir -p "$DEPS_DIR/scripts" "$DEPS_DIR/deploy" \
    || ! cp "$ROOT/scripts/test-deps.sh" "$DEPS_SCRIPT" \
    || ! cp "$ROOT/deploy/docker-compose.test-deps.yml" "$DEPS_DIR/deploy/"; then
    missing L2 "测试依赖容器" "无法准备隔离编排"
    return 1
  fi
  if ! empty_deps_project; then
    missing L2 "测试依赖容器" "同名随机项目已有资源或查询失败;不启动、不清理 Docker 资源"
    return 1
  fi
  # 必须在 up 之前登记:部分容器启动后 up 非零退出也要拆除本轮资源。
  DEPS_OWNED=1
  step L2 "起测试依赖容器 test-deps.sh up" \
    env DF_TEST_DEPS_PROJECT="$DEPS_PROJECT" bash "$DEPS_SCRIPT" up
  [[ ${FAIL[L2]} -eq 0 ]]
}

# 防御异常的外来容器:Compose 在容器标签中带实际编排路径。
# 即使随机项目名意外冲突,只要发现不是本轮隔离目录的容器就不执行 compose down。
verify_deps_ownership() {
  local filter="label=com.docker.compose.project=$DEPS_PROJECT" ids id owner
  ids="$(docker ps -aq --filter "$filter")" || return 1
  while IFS= read -r id; do
    [[ -n "$id" ]] || continue
    owner="$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.project.config_files" }}' "$id")" \
      || return 1
    [[ "$owner" == "$DEPS_DIR/deploy/docker-compose.test-deps.yml" ]] || return 1
  done <<<"$ids"
  docker network ls -q --filter "$filter" >/dev/null || return 1
  docker volume ls -q --filter "$filter" >/dev/null || return 1
}

deps_notice() {
  printf '  测试依赖保留在 %s;人工核对后清理命令: DF_TEST_DEPS_PROJECT=%q bash %q down\n' \
    "$DEPS_DIR" "$DEPS_PROJECT" "$DEPS_SCRIPT"
}

deps_down() {
  [[ -n "$DEPS_DIR" ]] || return 0
  if [[ $DEPS_OWNED -eq 0 ]]; then
    # 未调用 up:只清除 mktemp 明确新建的隔离目录,完全不碰 Docker。
    rm -rf -- "$DEPS_DIR"
    return
  fi
  if [[ "${DF_GATE_KEEP_DEPS:-}" == "1" ]]; then
    deps_notice
    return
  fi
  if ! verify_deps_ownership >"$LOGS/test-deps-down.log" 2>&1; then
    echo "  警告:不能证明测试依赖仍归本轮所有,不执行拆除"
    printf '  测试依赖保留在 %s;先核实项目 %s 的归属,不要直接拆除\n' "$DEPS_DIR" "$DEPS_PROJECT"
    return
  fi
  if env DF_TEST_DEPS_PROJECT="$DEPS_PROJECT" bash "$DEPS_SCRIPT" down \
    >>"$LOGS/test-deps-down.log" 2>&1; then
    rm -rf -- "$DEPS_DIR"
  else
    echo "  警告:测试依赖容器未能拆除,见 .gate-out/logs/test-deps-down.log"
    deps_notice
  fi
}

run_l2() {
  layer L2 "L2 集成(17 §2.3)"
  need_python L2 "pytest -m live" || return
  local targets
  targets="$(live_targets "${1:-}")"
  note L2 "用例范围:$targets"
  deps_up || return
  # shellcheck disable=SC2086 # targets 是以空格分隔的路径列表
  step L2 "pytest -m live $targets" env DF_TEST_DEPS_PROJECT="$DEPS_PROJECT" bash -c \
    'urls="$(bash "$1" env)" || exit; eval "$urls" || exit; shift
     cd server && .venv/bin/pytest -q -p no:cacheprovider -m live "$@"' bash "$DEPS_SCRIPT" $targets
}

run_l3() {
  layer L3 "L3 协议(17 §2.4、§4)"
  if [[ ! -f "$ROOT/contract-tests/tools/validate.py" ]]; then
    missing L3 "contract-tests" "仓库里没有 contract-tests/(P0-18 交付),协议层不能跳过"
    return
  fi
  step L3 "validate.py --self-test" python3 contract-tests/tools/validate.py --self-test
  step L3 "摘要清单重算 validate.py manifest" python3 contract-tests/tools/validate.py manifest
  step L3 "只加不改 check_compat.py --self-test" python3 contract-tests/tools/check_compat.py --self-test
  step L3 "只加不改 check_compat.py(HEAD → 工作区)" python3 contract-tests/tools/check_compat.py
  if [[ -f "$ROOT/scripts/check_contract_neutrality.py" ]]; then
    step L3 "中立性扫描自测(16:SEP-1.9)" python3 scripts/check_contract_neutrality.py --self-test
    step L3 "中立性扫描 contract-tests/(16:SEP-1.9)" python3 scripts/check_contract_neutrality.py
  else
    missing L3 "中立性扫描" "缺 scripts/check_contract_neutrality.py(P0-18 交付)"
  fi
  if [[ -d "$ROOT/server/tests/contract" ]]; then
    note L3 "server/tests/contract 随 L1 的 pytest 执行"
  else
    note L3 "server/tests/contract 尚未建立(数据基座作为生产方、消费方的适配器由 P1-03 起各包补)"
  fi
}

run_l5() {
  layer L5 "L5 安全子集(17 §2.6)"
  need_python L5 "pytest -m security" || return
  # pytest 没收集到用例时退出码 5:在骨架期如实报告为 0 个用例,不当作失败也不当作通过的证据。
  step L5 "pytest -m security" bash -c \
    'cd server && .venv/bin/pytest -q -p no:cacheprovider -m security; rc=$?; [[ $rc -eq 5 ]] && echo "security 用例 0 个" && rc=0; exit $rc'
  if grep -q "security 用例 0 个" "$LOGS"/*-L5.log 2>/dev/null; then note L5 "security 用例 0 个(《07》附录 A、令牌集由 P1-05 起补)"; fi
}

run_l8() {
  layer L8 "L8 AI 评测子集(17 §2.9)"
  if [[ -f "$ROOT/scripts/ai_eval.py" ]]; then
    step L8 "ai_eval.py --provider fake --subset fake" "$PY" scripts/ai_eval.py --provider fake --subset fake
  elif find "$ROOT/server/datafoundation/ai" -name '*.py' ! -name '__init__.py' | grep -q .; then
    missing L8 "ai_eval.py" "ai/ 已有代码但缺 scripts/ai_eval.py(P1-16 交付)"
  else
    note L8 "未建立:scripts/ai_eval.py 与 ai/ 由 P1-16 交付,本层 0 项"
  fi
}

run_docs() {
  layer DOC "文档(00 §6.1)"
  step DOC "改过的文档 check_docs" python3 scripts/check_docs.py
}

# ---------------------------------------------------------------- 期闸门专项

run_phase_extras() {
  local phase="$1"
  layer EXT "期闸门专项(17 §7;16 §3.5 R5、§5.4 D8)"
  if [[ -z "${DF_ZENS_DIR:-}" ]]; then
    missing EXT "R5 复制检测、D8 不相交" "未设 DF_ZENS_DIR(主程序只读检出)"
  else
    step EXT "R5 check_separation copy" python3 scripts/check_separation.py copy --zens-dir "$DF_ZENS_DIR"
    step EXT "D8 check_deploy_separation --zens-dir" python3 scripts/check_deploy_separation.py --zens-dir "$DF_ZENS_DIR"
  fi
  if need_node EXT "L4 端到端"; then
    step EXT "L4 web e2e(Playwright)" bash -c 'cd web && npm run -s e2e'
  fi
  if need_python EXT "验收要点反查表"; then
    step EXT "验收要点反查表(17-11)" bash -c \
      'cd server && DF_REQ_INDEX=../.gate-out/req-index.json .venv/bin/pytest -q -p no:cacheprovider --collect-only >/dev/null'
  fi
  note EXT "L6 性能、L7 演练与人工条目由执行人在闸门报告里逐项填写(17 §1.3)"
  [[ "$phase" == "release" ]] || return 0
  step EXT "许可证 --release(待批即失败,GR-06)" python3 scripts/check_licenses.py --release --sbom "$OUT/sbom.json"
  step EXT "前端依赖漏洞扫描(高危即失败,GR-06)" bash -c 'cd web && npm audit --omit=dev --audit-level=high'
  note EXT "Python 依赖漏洞扫描工具未定(遗留,见 docs/progress/P1-02.md),GR-06 该半由执行人填证据"
}

# ---------------------------------------------------------------- 汇总

summary() {
  local total_fail=0 id
  printf '\n== 汇总(每层 通过 / 失败 / 跳过)\n'
  : >"$OUT/summary.tsv"
  for id in "${LAYER_ORDER[@]}"; do
    printf '  %-4s 通过 %3s  失败 %3s  跳过 %3s  %s\n' "$id" "${PASS[$id]}" "${FAIL[$id]}" "${SKIP[$id]}" "${NOTE[$id]}"
    printf '%s\t%s\t%s\t%s\t%s\n' "$id" "${PASS[$id]}" "${FAIL[$id]}" "${SKIP[$id]}" "${NOTE[$id]}" >>"$OUT/summary.tsv"
    total_fail=$((total_fail + FAIL[$id]))
  done
  if [[ $total_fail -gt 0 ]]; then
    printf '\n失败的步骤:\n'
    printf '  - %s\n' "${FAILED_STEPS[@]}"
  fi
  printf 'DF-GATE-SUMMARY mode=%s failed_steps=%s\n' "$MODE" "$total_fail"
  [[ $total_fail -eq 0 ]]
}

prepare() {
  rm -rf "$LOGS"
  mkdir -p "$LOGS"
  trap deps_down EXIT
}

cmd_commit() {
  prepare
  run_l0
  run_l1
  run_l2
  run_l3
  run_l5
  run_l8
  run_docs
  summary
}

cmd_phase() {
  local phase="$1"
  prepare
  run_l0
  run_l1
  if [[ "$phase" != "0" ]]; then run_l2 all; fi
  run_l3
  if [[ "$phase" != "0" ]]; then
    run_l5
    run_l8
  fi
  run_docs
  [[ "$phase" == "0" ]] || run_phase_extras "$phase"
  local ok=0
  summary || ok=1
  python3 "$ROOT/scripts/gate_report.py" --kind "$phase" --out-dir "$ROOT/research/gates" --gate-out "$OUT" || ok=1
  return $ok
}

cmd_setup() {
  [[ -x "$PY" ]] || /usr/bin/env python3.12 -m venv "$VENV" || { echo "需要 Python 3.12(02 §9)" >&2; return 2; }
  "$PY" -m pip install -q --require-hashes -r "$ROOT/server/requirements-dev.lock" || return 1
  (cd "$ROOT/web" && npm ci --no-audit --no-fund) || return 1
  echo "setup 完成:server/.venv 与 web/node_modules 已按锁文件安装"
}

cmd_self_test() {
  prepare
  layer SELF "闸门脚本自测"
  local s
  for s in check_licenses check_versions check_separation check_env check_deploy_separation check_docs; do
    step SELF "$s --self-test" python3 "scripts/$s.py" --self-test
  done
  step SELF "check-file-size.sh --self-test" scripts/check-file-size.sh --self-test
  step SELF "scan-secrets.sh --self-test" scripts/scan-secrets.sh --self-test
  if need_node SELF "web 脚本自测"; then
    step SELF "arch-check.mjs --self-test" node web/scripts/arch-check.mjs --self-test
    step SELF "api-check.mjs --self-test" node web/scripts/api-check.mjs --self-test
  fi
  summary
}

# 只加载函数、不执行(server/tests/gate 用它单测计数与汇总逻辑)。
[[ "${DF_GATE_SOURCE_ONLY:-}" == "1" ]] && return 0

MODE="${1:-}"
case "$MODE" in
  commit) cmd_commit ;;
  phase)
    [[ "${2:-}" =~ ^[0-4]$ ]] || { echo "用法:scripts/gate.sh phase <0-4>" >&2; exit 2; }
    MODE="phase$2"
    cmd_phase "$2"
    ;;
  release) cmd_phase release ;;
  setup) cmd_setup ;;
  self-test) cmd_self_test ;;
  *)
    echo "用法:scripts/gate.sh commit | phase <0-4> | release | setup | self-test" >&2
    exit 2
    ;;
esac
