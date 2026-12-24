#!/bin/sh
# Explicit operator confirmation; never restart on ambiguous restore failure.
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
name=${1:-}
case "$name" in df-*[!0-9-]*|''|*[!a-zA-Z0-9-]*) echo "invalid backup name" >&2; exit 2;; df-*) ;; *) exit 2;; esac
if [ "${2:-}" != "--yes" ]; then
  printf '%s\n' '恢复将丢弃备份时刻后的数据；请输入 yes 确认。'
  IFS= read -r answer
  [ "$answer" = yes ] || exit 1
fi
compose() { docker compose --env-file "$root/deploy/.env" -f "$root/deploy/docker-compose.yml" --profile tools "$@"; }
compose run --rm --no-deps df-tools df-admin backup verify "$name"
running=$(compose ps --status running --services)
stop_server=0
stop_worker=0
printf '%s\n' "$running" | grep -qx df-server && stop_server=1 || :
printf '%s\n' "$running" | grep -qx df-worker && stop_worker=1 || :
[ "$stop_worker" = 0 ] || compose stop df-worker
[ "$stop_server" = 0 ] || compose stop df-server
if ! docker compose --env-file "$root/deploy/.env" -f "$root/deploy/docker-compose.yml" \
    -f "$root/deploy/operations/restore.yml" --profile tools run --rm --no-deps df-tools \
    df-admin restore --from "$name" --yes --offline-confirmed; then
  echo "恢复失败；服务保持停止。核对恢复标记、元数据库与保留的文件世代后再恢复。" >&2
  exit 1
fi
[ "$stop_server" = 0 ] || compose up -d --wait df-server
[ "$stop_worker" = 0 ] || compose up -d --wait df-worker
