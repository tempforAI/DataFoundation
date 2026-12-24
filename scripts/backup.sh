#!/bin/sh
# Run only with explicit operator invocation; no scheduled/production action here.
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
exec docker compose --env-file "$root/deploy/.env" -f "$root/deploy/docker-compose.yml" --profile tools run --rm --no-deps df-tools df-admin backup run --purpose "${1:-manual}"
