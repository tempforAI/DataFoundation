#!/usr/bin/env bash
# Six reviewed ordinary synthetic metadata, file and owner SQL cases on one public GitHub runner.
# Neither the full test-deps stack nor any deployed database is used.
set -euo pipefail
set +x
umask 077

[[ "${GITHUB_ACTIONS:-}" == true && "${RUNNER_ENVIRONMENT:-}" == github-hosted ]]
[[ "${RUNNER_OS:-}" == Linux && "${RUNNER_ARCH:-}" == X64 ]]
[[ "${GITHUB_REPOSITORY:-}" == tempforAI/DataFoundation ]]
[[ "${GITHUB_REF:-}" == refs/heads/codex/public-cohort4-pg-ordinary6 ]]
[[ -d "${RUNNER_TEMP:-}" && ! -L "$RUNNER_TEMP" ]]
root="$(git rev-parse --show-toplevel)"
cd "$root"
python="$root/server/.venv/bin/python"
test -x "$python"

image='pgvector/pgvector:pg16@sha256:e6d8e5e37ceb25639628e11ca011b90ff6f2b7beb9c2698b2575f3b0038a4c30'
digest='sha256:e6d8e5e37ceb25639628e11ca011b90ff6f2b7beb9c2698b2575f3b0038a4c30'
owner="df-public-pg6-$(openssl rand -hex 12)"
tmp="$(mktemp -d "$RUNNER_TEMP/df-pg6.XXXXXXXX")"
label="org.datafoundation.ci.owner=$owner"
cidfile="$tmp/container-id"
creation_attempted=0

cleanup() {
    local rc=$? clean=0 id='' actual='' state='' remaining=''
    trap - EXIT
    set +e
    if [[ "$creation_attempted" == 1 ]]; then
        if [[ -s "$cidfile" ]]; then
            id="$(cat "$cidfile")"
        elif remaining="$(docker ps -aq --no-trunc --filter "label=$label" 2>"$tmp/cleanup.log")"; then
            id="$remaining"
        else
            clean=1
        fi
    fi
    if [[ -n "$id" ]]; then
        if [[ ! "$id" =~ ^[a-f0-9]{64}$ ]]; then
            clean=1
        else
            actual="$(docker inspect --format '{{.Id}} {{.Name}} {{index .Config.Labels "org.datafoundation.ci.owner"}}' "$id" 2>"$tmp/cleanup.log")"
            if [[ "$actual" != "$id /$owner $owner" ]]; then
                clean=1
            else
                state="$(docker inspect --format '{{.State.Status}}' "$id" 2>>"$tmp/cleanup.log")"
                if [[ "$state" == running ]]; then
                    docker stop --time 10 "$id" >>"$tmp/cleanup.log" 2>&1 || clean=1
                    state="$(docker inspect --format '{{.State.Status}}' "$id" 2>>"$tmp/cleanup.log")"
                    if [[ "$state" == exited ]]; then
                        echo 'Owned PostgreSQL container actually stopped (exited).'
                    else
                        clean=1
                    fi
                elif [[ "$rc" == 0 || ( "$state" != created && "$state" != exited ) ]]; then
                    clean=1
                fi
                if [[ "$state" == exited || "$state" == created ]]; then
                    docker rm "$id" >>"$tmp/cleanup.log" 2>&1 || clean=1
                else
                    clean=1
                fi
                if remaining="$(docker ps -aq --no-trunc --filter "label=$label" 2>>"$tmp/cleanup.log")" && [[ -z "$remaining" ]]; then
                    echo 'Owned PostgreSQL container absent after cleanup.'
                else
                    clean=1
                fi
            fi
        fi
    fi
    if [[ "$tmp" == "$RUNNER_TEMP"/df-pg6.* && -d "$tmp" && ! -L "$tmp" && -O "$tmp" ]]; then
        rm -rf -- "$tmp" || clean=1
        [[ ! -e "$tmp" ]] || clean=1
    else
        clean=1
    fi
    unset POSTGRES_PASSWORD DF_TEST_META_PG_URL PGSSLROOTCERT PGSSLMODE
    if [[ "$clean" != 0 ]]; then
        echo 'Owned resource cleanup did not verify; job failed.'
        exit 1
    fi
    echo 'Private fixture files removed; no raw logs or credentials uploaded.'
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

private() {
    local stage="$1"
    shift
    local rc=0
    "$@" >"$tmp/$stage.log" 2>&1 || rc=$?
    if [[ "$rc" != 0 ]]; then
        printf 'Stage %s failed (RC=%s); raw output withheld.\n' "$stage" "$rc"
        return "$rc"
    fi
    printf 'Stage %s passed.\n' "$stage"
}

capacity() {
    local floor="$1" docker_root free_runner free_docker mem driver
    docker_root="$(docker info --format '{{.DockerRootDir}}' 2>"$tmp/docker-info.log")"
    driver="$(docker info --format '{{.CgroupDriver}}' 2>>"$tmp/docker-info.log")"
    [[ "$driver" == systemd || "$driver" == cgroupfs ]]
    [[ "$docker_root" == /* && -d "$docker_root" ]]
    free_runner="$(df -PB1 "$RUNNER_TEMP" | awk 'NR==2 { print $4 }')"
    free_docker="$(df -PB1 "$docker_root" | awk 'NR==2 { print $4 }')"
    mem="$(awk '/^MemAvailable:/ {printf "%.0f\n", $2 * 1024}' /proc/meminfo)"
    [[ "$free_runner" =~ ^[0-9]+$ && "$free_docker" =~ ^[0-9]+$ ]]
    [[ "$mem" =~ ^[0-9]+$ ]]
    (( free_runner >= floor && free_docker >= floor && mem >= 4294967296 ))
    printf 'Available bytes: runner=%s image-store=%s RAM=%s; cgroup=%s\n' "$free_runner" "$free_docker" "$mem" "$driver"
}
capacity 4294967296
initial_containers="$(docker ps -aq 2>"$tmp/docker-list.log")" || { echo 'Cannot verify Docker host contents.'; exit 1; }
[[ -z "$initial_containers" ]] || { echo 'Runner is not an empty Docker host.'; exit 1; }
unset initial_containers

# Manifest and pull are limited to this one original immutable image.
private manifest docker manifest inspect --verbose "$image"
"$python" - "$tmp/manifest.log" <<'PY'
import json
import sys
from pathlib import Path
payload = json.loads(Path(sys.argv[1]).read_text())
records = payload if isinstance(payload, list) else [payload]
platforms = [r.get("Descriptor", {}).get("platform", {}) for r in records]
assert any(p.get("os") == "linux" and p.get("architecture") == "amd64" for p in platforms)
print("Pinned image manifest: Linux amd64 present.")
PY
private pull docker pull --platform linux/amd64 "$image"
actual="$(docker image inspect --format '{{.Os}}/{{.Architecture}} {{join .RepoDigests " "}}' "$image" 2>"$tmp/image.log")"
[[ "$actual" == linux/amd64\ * ]]
case " $actual " in
    *" pgvector/pgvector@$digest "*|*" docker.io/pgvector/pgvector@$digest "*) ;;
    *) echo 'Pinned image digest did not verify.'; exit 1 ;;
esac
echo 'Pinned image digest and architecture verified.'
capacity 2147483648

# All credentials and certs are freshly generated for this disposable fixture.
# The CA private key never enters the container.
mkdir -m 700 "$tmp/input"
private ca openssl req -x509 -newkey rsa:2048 -nodes -days 2 \
    -subj '/CN=DF synthetic metadata CA' \
    -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign' \
    -keyout "$tmp/ca.key" -out "$tmp/ca.pem"
private server-csr openssl req -newkey rsa:2048 -nodes -subj '/CN=127.0.0.1' \
    -keyout "$tmp/input/server.key" -out "$tmp/server.csr"
printf 'subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n' >"$tmp/server.ext"
private server-cert openssl x509 -req -days 2 -in "$tmp/server.csr" -CA "$tmp/ca.pem" \
    -CAkey "$tmp/ca.key" -CAcreateserial -extfile "$tmp/server.ext" -out "$tmp/input/server.crt"
private certificate openssl verify -CAfile "$tmp/ca.pem" -verify_ip 127.0.0.1 "$tmp/input/server.crt"
rm -f "$tmp/ca.key" "$tmp/ca.srl" "$tmp/server.csr" "$tmp/server.ext"

# The image uses its original entrypoint. Its initial local socket bootstrap is
# restricted to the synthetic df_test account; every TCP connection is SSL/SCRAM.
cat >"$tmp/input/pg_hba.conf" <<'HBA'
local all df_test trust
local all all scram-sha-256
hostssl all all 0.0.0.0/0 scram-sha-256
hostssl all all ::/0 scram-sha-256
HBA
chmod 600 "$tmp/input/"* "$tmp/ca.pem"
POSTGRES_PASSWORD="$(openssl rand -hex 32)"
[[ "$POSTGRES_PASSWORD" =~ ^[a-f0-9]{64}$ ]]
export POSTGRES_PASSWORD
printf '::add-mask::%s\n' "$POSTGRES_PASSWORD"

creation_attempted=1
private create docker create --name "$owner" --label "$label" --cidfile "$cidfile" \
    --platform linux/amd64 --memory 512m --cpus 1.0 --tmpfs /var/lib/postgresql/data \
    --publish 127.0.0.1::5432 --mount "type=bind,source=$tmp/input,target=/run/df-test-input,readonly" \
    --env POSTGRES_USER=df_test --env POSTGRES_DB=df_test --env POSTGRES_PASSWORD \
    --env POSTGRES_HOST_AUTH_METHOD=scram-sha-256 --entrypoint /bin/sh "$image" -ec '
        umask 077
        mkdir -p /run/df-test-tls
        cp /run/df-test-input/server.crt /run/df-test-tls/server.crt
        cp /run/df-test-input/server.key /run/df-test-tls/server.key
        cp /run/df-test-input/pg_hba.conf /run/df-test-tls/pg_hba.conf
        chown -R postgres:postgres /run/df-test-tls
        chmod 700 /run/df-test-tls
        chmod 600 /run/df-test-tls/*
        exec docker-entrypoint.sh postgres -c ssl=on \
          -c ssl_cert_file=/run/df-test-tls/server.crt -c ssl_key_file=/run/df-test-tls/server.key \
          -c hba_file=/run/df-test-tls/pg_hba.conf
    '
cid="$(cat "$cidfile")"
[[ "$cid" =~ ^[a-f0-9]{64}$ ]]
[[ "$(docker inspect --format '{{.Id}} {{.Name}} {{index .Config.Labels "org.datafoundation.ci.owner"}}' "$cid")" == "$cid /$owner $owner" ]]
[[ "$(docker inspect --format '{{.HostConfig.Memory}} {{.HostConfig.NanoCpus}}' "$cid")" == "536870912 1000000000" ]]
private start docker start "$cid"
# Require the actual original resource caps, not merely declaration.
[[ "$(docker exec "$cid" cat /sys/fs/cgroup/memory.max 2>"$tmp/cgroup.log")" == 536870912 ]]
cpu_limit="$(docker exec "$cid" cat /sys/fs/cgroup/cpu.max 2>>"$tmp/cgroup.log")"
read -r quota period <<<"$cpu_limit"
[[ "$quota" =~ ^[0-9]+$ && "$period" =~ ^[0-9]+$ && "$quota" == "$period" ]]
echo 'Actual container cgroup v2: 512 MiB and one CPU.'
mapped="$(docker port "$cid" 5432/tcp 2>"$tmp/port.log")"
[[ "$mapped" =~ ^127\.0\.0\.1:([0-9]{1,5})$ ]]
port="${BASH_REMATCH[1]}"
(( 10#$port > 0 && 10#$port <= 65535 ))
for ((n=1;n<=60;n++)); do
    if docker exec "$cid" pg_isready -h 127.0.0.1 -U df_test -d df_test >"$tmp/ready.log" 2>&1; then
        break
    fi
    (( n < 60 )) || { echo 'Owned PostgreSQL readiness timed out.'; exit 1; }
    sleep 2
done

# The fixture's DSN rewrites discard query parameters; the pinned asyncpg
# driver reads verify-full and its CA from the environment when SSL is omitted.
unset DF_TEST_SRC_PG16_URL DF_TEST_SRC_PG12_URL DF_TEST_SRC_MYSQL_URL DF_TEST_SRC_MSSQL_URL
unset DF_TEST_TLS_CA DF_TEST_TLS_WRONG_CA
unset PGSSLCERT PGSSLKEY PGSSLCRL PGSSLNEGOTIATION PGHOST PGPORT PGUSER PGDATABASE PGPASSWORD
unset PGSERVICE PGSERVICEFILE PGPASSFILE PGOPTIONS PGTARGETSESSIONATTRS PGSSLMINPROTOCOLVERSION PGSSLMAXPROTOCOLVERSION
export PGSSLMODE=verify-full
export PGSSLROOTCERT="$tmp/ca.pem"
export DF_TEST_META_PG_URL="postgresql://df_test:$POSTGRES_PASSWORD@127.0.0.1:$port/df_test"
printf '::add-mask::%s\n' "$DF_TEST_META_PG_URL"
unset POSTGRES_PASSWORD
"$python" - >"$tmp/pg-check.log" 2>&1 <<'PY' || { echo 'Actual locked PostgreSQL/TLS/vector preflight failed.'; exit 1; }
import asyncio
import os
from importlib.metadata import version
import asyncpg

async def main():
    assert version("asyncpg") == "0.32.0"
    conn = await asyncpg.connect(os.environ["DF_TEST_META_PG_URL"])
    try:
        v = int(await conn.fetchval("SHOW server_version_num"))
        assert 160000 <= v < 170000
        assert v == 160016
        ssl = await conn.fetchrow("SELECT ssl,version FROM pg_stat_ssl WHERE pid=pg_backend_pid()")
        assert ssl and ssl["ssl"] is True and ssl["version"] in {"TLSv1.2", "TLSv1.3"}
        rules = await conn.fetch("SELECT type,auth_method,error FROM pg_hba_file_rules")
        assert rules and all(r["error"] is None for r in rules)
        tcp = [r for r in rules if r["type"] != "local"]
        assert tcp and all(r["type"] == "hostssl" and r["auth_method"] == "scram-sha-256" for r in tcp)
        await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        ext = str(await conn.fetchval("SELECT extversion FROM pg_extension WHERE extname='vector'"))
        assert ext and ext[0].isdigit() and len(ext) < 24
        assert all(c in "0123456789." for c in ext)
        assert ext == "1.0.0"
        print(f"PostgreSQL {v}, {ssl['version']}, vector {ext}, SSL-only SCRAM.")
    finally:
        await conn.close()

asyncio.run(main())
PY
# Only a strictly validated single safe summary can leave the private log.
"$python" - "$tmp/pg-check.log" <<'PY'
import re
import sys
from pathlib import Path
s = Path(sys.argv[1]).read_text()
assert re.fullmatch(r"PostgreSQL 16[0-9]{4}, TLSv1\.[23], vector [0-9.]{1,23}, SSL-only SCRAM\.\n", s)
print(s, end="")
PY
capacity 2147483648

cd "$root/server"
export DF_TEST_GATE=1
unset DF_REQ_INDEX
rc=0
"$python" -m pytest -q -x -p no:cacheprovider --basetemp="$tmp/pytest-tmp" \
    --junitxml="$tmp/ordinary6.xml" tests/live/jobs/test_queue_live.py::test_same_idempotency_key_twice_has_no_effect_and_dedupe_merges \
    tests/live/jobs/test_maintenance_live.py::test_anchor_and_verify_jobs_run_and_chain_the_next_occurrence \
    tests/live/store/test_operational_metrics.py::test_actual_metrics_log_uses_same_metadata_snapshot \
    tests/live/store/test_migrate.py::test_selfcheck_rerun_passes_on_clean_database \
    tests/live/connect/test_file_owner_csv.py::test_owner_csv_preview_land_native_and_catalog \
    tests/live/gateway/test_owner_csv_query_export.py::test_owner_csv_query_and_export \
    >"$tmp/pytest.log" 2>&1 || rc=$?
printf 'Original selected PostgreSQL ordinary nodes returned RC=%s.\n' "$rc"
# Never print exception messages, raw XML, test output or fixture reprs in public CI.
"$python" - "$tmp/ordinary6.xml" "$rc" <<'PY'
import sys
from pathlib import Path
from xml.etree import ElementTree as ET
p = Path(sys.argv[1])
rc = int(sys.argv[2])
if not p.is_file():
    print("No terminal JUnit report; not passed.")
    raise SystemExit(1)
try:
    cases = ET.parse(p).findall(".//testcase")
except ET.ParseError:
    print("JUnit report incomplete; not passed.")
    raise SystemExit(1) from None
counts = {k: sum(c.find(k) is not None for c in cases) for k in ("failure", "error", "skipped")}
print(f"JUnit: cases={len(cases)}, failures={counts['failure']}, errors={counts['error']}, skipped={counts['skipped']}.")
expected = [
    ("tests.live.jobs.test_queue_live", "test_same_idempotency_key_twice_has_no_effect_and_dedupe_merges"),
    ("tests.live.jobs.test_maintenance_live", "test_anchor_and_verify_jobs_run_and_chain_the_next_occurrence"),
    ("tests.live.store.test_operational_metrics", "test_actual_metrics_log_uses_same_metadata_snapshot"),
    ("tests.live.store.test_migrate", "test_selfcheck_rerun_passes_on_clean_database"),
    ("tests.live.connect.test_file_owner_csv", "test_owner_csv_preview_land_native_and_catalog"),
    ("tests.live.gateway.test_owner_csv_query_export", "test_owner_csv_query_and_export"),
]
observed = [(c.get("classname"), c.get("name")) for c in cases]
for name in expected:
    matches = [c for c in cases if (c.get("classname"), c.get("name")) == name]
    if len(matches) == 1:
        state = next((k for k in ("failure","error","skipped") if matches[0].find(k) is not None), "passed")
    else:
        state = "not-run" if not matches else "duplicate"
    print(f"{name[0]}.{name[1]}: {state}")
assert rc == 0 and len(cases) == 6 and not any(counts.values())
assert sorted(observed) == sorted(expected) and all(len(c) == 0 for c in cases)
print("6 exact ordinary cases passed on one source, including owner SQL and CSV export; not full E-01, C-30 or L2.")
PY
[[ "$(docker inspect --format '{{.State.Status}}' "$cid")" == running ]]
git diff --quiet HEAD --
