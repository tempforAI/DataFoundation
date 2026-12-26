#!/usr/bin/env bash
# 测试依赖容器的起停(17 §2.3;编排在 deploy/docker-compose.test-deps.yml)。
#   scripts/test-deps.sh up     生成口令(首次)→ 起容器并等健康 → 写 deploy/.test-deps.urls
#   scripts/test-deps.sh env    打印 export DF_TEST_*_URL=…(供 eval;内容含口令,只给本机测试进程)
#   scripts/test-deps.sh down   停容器、删卷、删两个口令文件
#   scripts/test-deps.sh status 列出容器状态
# 项目名:DF_TEST_DEPS_PROJECT,缺省按检出目录算一个短摘要,保证几个工作树并行时容器名不冲突。
# 两个生成文件都在 .gitignore 里、权限 600;口令只在本机,不打印到闸门日志(env 子命令的输出由调用方 eval)。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_FILE="$ROOT/deploy/docker-compose.test-deps.yml"
SECRETS="$ROOT/deploy/.test-deps.env"
URLS="$ROOT/deploy/.test-deps.urls"
TLS_DIR="$ROOT/deploy/.test-deps-tls"

default_project() {
  local digest
  digest="$(printf '%s' "$ROOT" | sha256sum | cut -c1-8)"
  printf 'df-testdeps-%s' "$digest"
}
export DF_TEST_DEPS_PROJECT="${DF_TEST_DEPS_PROJECT:-$(default_project)}"
[[ "$DF_TEST_DEPS_PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || { echo "test-deps: 项目名无效" >&2; exit 2; }

compose() {
  docker compose --project-name "$DF_TEST_DEPS_PROJECT" --env-file "$SECRETS" -f "$COMPOSE_FILE" "$@"
}

gen_secret() { openssl rand -hex 24; }

owned_secrets() {
  [[ -f "$SECRETS" && ! -L "$SECRETS" && -O "$SECRETS" ]] &&
    [[ "$(secret DF_TEST_DEPS_PROJECT)" == "$DF_TEST_DEPS_PROJECT" ]]
}

ensure_secrets() {
  if [[ -e "$SECRETS" || -L "$SECRETS" ]]; then
    owned_secrets || { echo "test-deps: 口令文件归属不匹配" >&2; return 1; }
    return
  fi
  umask 077
  {
    echo "# 由 scripts/test-deps.sh 生成;只给本机测试容器用,勿入库(.gitignore 已忽略)"
    echo "DF_TEST_DEPS_PROJECT=$DF_TEST_DEPS_PROJECT"
    echo "DF_TEST_PG_PASSWORD=$(gen_secret)"
    echo "DF_TEST_MYSQL_ROOT_PASSWORD=$(gen_secret)"
    echo "DF_TEST_MYSQL_PASSWORD=$(gen_secret)"
    # SQL Server 口令复杂度要求大小写、数字至少三类(其文档的口令策略)。
    echo "DF_TEST_MSSQL_PASSWORD=Df$(gen_secret)"
  } >"$SECRETS"
}

secret() { grep -E "^$1=" "$SECRETS" | head -n1 | cut -d= -f2-; }

owned_tls() {
  [[ -d "$TLS_DIR" && ! -L "$TLS_DIR" && -O "$TLS_DIR" ]] || return 1
  [[ -f "$TLS_DIR/.owner" && ! -L "$TLS_DIR/.owner" && -O "$TLS_DIR/.owner" ]] || return 1
  [[ "$(cat "$TLS_DIR/.owner")" == "$DF_TEST_DEPS_PROJECT" ]]
}

ensure_tls() {
  if [[ -e "$TLS_DIR" || -L "$TLS_DIR" ]]; then
    owned_tls || { echo "test-deps: TLS目录归属不匹配" >&2; return 1; }
    local file
    for file in ca.pem wrong-ca.pem server.crt server.key; do
      [[ -f "$TLS_DIR/$file" && ! -L "$TLS_DIR/$file" && -O "$TLS_DIR/$file" ]] || return 1
    done
    openssl x509 -in "$TLS_DIR/server.crt" -checkend 3600 -noout >/dev/null || {
      echo "test-deps: TLS合成证书过期,请先 down 再 up" >&2; return 1;
    }
    return
  fi
  umask 077
  local tmp
  tmp="$(mktemp -d "${TLS_DIR}.XXXXXX")" || return 1
  if ! (
    printf '%s\n' "$DF_TEST_DEPS_PROJECT" >"$tmp/.owner" &&
    openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj '/CN=DF synthetic test CA' \
      -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign' \
      -keyout "$tmp/ca.key" -out "$tmp/ca.pem" >/dev/null 2>&1 &&
    openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj '/CN=DF unrelated test CA' \
      -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign' \
      -keyout "$tmp/wrong-ca.key" -out "$tmp/wrong-ca.pem" >/dev/null 2>&1 &&
    openssl req -newkey rsa:2048 -nodes -subj '/CN=df-source.test.invalid' \
      -keyout "$tmp/server.key" -out "$tmp/server.csr" >/dev/null 2>&1 &&
    printf '%s\n' 'subjectAltName=DNS:df-source.test.invalid' 'extendedKeyUsage=serverAuth' >"$tmp/san.cnf" &&
    openssl x509 -req -days 2 -in "$tmp/server.csr" -CA "$tmp/ca.pem" -CAkey "$tmp/ca.key" \
      -CAcreateserial -extfile "$tmp/san.cnf" -out "$tmp/server.crt" >/dev/null 2>&1 &&
    rm -f "$tmp/ca.key" "$tmp/wrong-ca.key" "$tmp/server.csr" "$tmp/ca.srl" "$tmp/san.cnf" &&
    chmod 700 "$tmp" &&
    chmod 600 "$tmp/server.key" "$tmp/server.crt" "$tmp/ca.pem" "$tmp/wrong-ca.pem" "$tmp/.owner"
  ); then
    rm -rf -- "$tmp"
    return 1
  fi
  if ! mv -T -- "$tmp" "$TLS_DIR"; then
    rm -rf -- "$tmp"
    return 1
  fi
}

host_port() {
  local mapped
  if ! mapped="$(compose port "$1" "$2")"; then
    echo "test-deps: 无法查询 $1 的宿主端口" >&2
    return 1
  fi
  if [[ ! "$mapped" =~ ^127\.0\.0\.1:([0-9]{1,5})$ ]]; then
    echo "test-deps: $1 的宿主端口映射无效" >&2
    return 1
  fi
  local port="${BASH_REMATCH[1]}"
  if (( 10#$port < 1 || 10#$port > 65535 )); then
    echo "test-deps: $1 的宿主端口范围无效" >&2
    return 1
  fi
  printf '%s' "$port"
}

write_urls() {
  local pg mysql mssql
  pg="$(secret DF_TEST_PG_PASSWORD)"
  mysql="$(secret DF_TEST_MYSQL_PASSWORD)"
  mssql="$(secret DF_TEST_MSSQL_PASSWORD)"
  # 单独捕获每个端口:不可把失败的命令替换嵌进 echo(它仍会返回成功)。
  local meta_port pg16_port pg12_port mysql_port mssql_port tmp
  meta_port="$(host_port meta-pg 5432)" || return 1
  pg16_port="$(host_port src-pg16 5432)" || return 1
  pg12_port="$(host_port src-pg12 5432)" || return 1
  mysql_port="$(host_port src-mysql 3306)" || return 1
  mssql_port="$(host_port src-mssql 1433)" || return 1
  # 五条都有效才原子发布文件,避免读到部分连接串。
  umask 077
  tmp="$(mktemp "${URLS}.XXXXXX")" || return 1
  if ! { printf '%s\n' \
    "export DF_TEST_META_PG_URL=postgresql://df_test:${pg}@127.0.0.1:${meta_port}/df_test" \
    "export DF_TEST_SRC_PG16_URL=postgresql://df_test:${pg}@127.0.0.1:${pg16_port}/df_test" \
    "export DF_TEST_SRC_PG12_URL=postgresql://df_test:${pg}@127.0.0.1:${pg12_port}/df_test" \
    "export DF_TEST_SRC_MYSQL_URL=mysql://df_test:${mysql}@127.0.0.1:${mysql_port}/df_test" \
    "export DF_TEST_SRC_MSSQL_URL=mssql://sa:${mssql}@127.0.0.1:${mssql_port}/master" && \
    printf 'export DF_TEST_TLS_CA=%q\nexport DF_TEST_TLS_WRONG_CA=%q\n' "$TLS_DIR/ca.pem" "$TLS_DIR/wrong-ca.pem"; } >"$tmp" \
    || ! mv -f "$tmp" "$URLS"; then
    rm -f "$tmp"
    return 1
  fi
}

case "${1:-}" in
  up)
    command -v docker >/dev/null || { echo "test-deps: 需要 docker" >&2; exit 2; }
    # 重启后宿主端口可能变化;失败时不得继续发布上一次的连接串。
    ensure_secrets
    rm -f "$URLS"
    ensure_tls
    compose up -d --wait --quiet-pull
    write_urls
    echo "test-deps: 项目 $DF_TEST_DEPS_PROJECT 已就绪(5 个容器);用 eval \"\$(scripts/test-deps.sh env)\" 取连接串"
    ;;
  env)
    owned_secrets && owned_tls && [[ -f "$URLS" && ! -L "$URLS" && -O "$URLS" ]] || { echo "test-deps: 还没 up 或归属不匹配" >&2; exit 2; }
    cat "$URLS"
    ;;
  status)
    [[ -f "$SECRETS" ]] || { echo "test-deps: 未启动"; exit 0; }
    owned_secrets || { echo "test-deps: 归属不匹配" >&2; exit 2; }
    compose ps
    ;;
  down)
    if [[ -e "$SECRETS" || -L "$SECRETS" ]]; then
      owned_secrets || { echo "test-deps: 归属不匹配,拒绝 down" >&2; exit 2; }
      if [[ -e "$TLS_DIR" || -L "$TLS_DIR" ]]; then
        owned_tls || { echo "test-deps: TLS归属不匹配,拒绝 down" >&2; exit 2; }
      fi
      compose down --volumes --remove-orphans --timeout 5
      if [[ -d "$TLS_DIR" ]]; then rm -rf -- "$TLS_DIR"; fi
      rm -f "$SECRETS" "$URLS"
    elif [[ -e "$TLS_DIR" || -L "$TLS_DIR" ]]; then
      echo "test-deps: 无可验证口令归属,拒绝清TLS" >&2; exit 2
    fi
    echo "test-deps: 项目 $DF_TEST_DEPS_PROJECT 已清理"
    ;;
  *)
    echo "用法:scripts/test-deps.sh up|env|status|down" >&2
    exit 2
    ;;
esac
