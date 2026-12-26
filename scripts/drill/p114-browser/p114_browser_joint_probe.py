"""Cloud-only synthetic P114 two-repository target probe (not production registry).

Run against a freshly bootstrapped, dedicated loopback ZenS process and a
dedicated PostgreSQL test cluster. No private credentials are emitted or written
by this probe. It uses only actual DF/ZenS interfaces, no remote mock transport.
"""

from __future__ import annotations

import asyncio
import json
import os
import resource
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import uvicorn

from datafoundation.api.app import create_app
from datafoundation.api.routes import CookieNames
from datafoundation.bridge.client import BridgeError
from datafoundation.bridge.manifest import SCOPES
from datafoundation.bridge.runtime import BridgeRuntime
from datafoundation.bridge.worker_target import worker_target
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Settings, load_settings
from datafoundation.connect.file_http_source import FileHttpSources, SourceDefinition
from datafoundation.connect.files.task import register as register_files
from datafoundation.connect.master_sync import runtime as master_runtime
from datafoundation.connect.master_sync.admission import FileAdmissionReader
from datafoundation.connect.master_sync.coordinator import MasterSyncCoordinator
from datafoundation.connect.master_sync.file_reader import EXTRA_MEMORY_MIB
from datafoundation.connect.master_sync.mapping import (
    FieldMapping,
    IdentityPart,
    MappingError,
    MappingSpec,
    parse_ontology,
)
from datafoundation.connect.master_sync.target import target_factory
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.gateway.assembly import container_memory_mib
from datafoundation.jobs.registry import Registry
from datafoundation.jobs.runtime import Runtime
from datafoundation.startup import Readiness, check_master_key
from datafoundation.store import Database, migrate
from datafoundation.store.db import Row
from datafoundation.tenancy.principal import resolve_session
from tests.support.env import base_env
from tests.support.metadb import NS_OWNER, MetaCluster, MetaDb, run

R = Path(__file__).resolve().parent
OWNER_EMAIL = "synthetic-owner@example.test"


def loopback_origin(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.port is None
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("synthetic probe requires a dedicated loopback HTTP origin")
    return value.rstrip("/")


def check(response: httpx.Response, expected: int, stage: str) -> httpx.Response:
    if response.status_code != expected:
        # Never include response payload, headers, query strings, or credentials.
        raise AssertionError(f"{stage}: status={response.status_code}, expected={expected}")
    return response


async def wait_for[V](label: str, call: Callable[[], Awaitable[V]], timeout: float = 30) -> V:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        result = await call()
        if result:
            return result
        await asyncio.sleep(0.1)
    raise AssertionError(f"timeout: {label}")


async def login(client: httpx.AsyncClient) -> dict[str, str]:
    login_response = check(
        await client.post(
            "/api/v1/auth/login",
            json={"email": OWNER_EMAIL, "password": os.environ["ZENS_ADMIN_PASSWORD"]},
        ),
        200,
        "synthetic Go owner login",
    )
    return {"Authorization": "Bearer " + login_response.json()["token"]}


async def df_login(
    zens: httpx.AsyncClient, auth: dict[str, str], browser: httpx.AsyncClient
) -> None:
    begin = check(await browser.get("/sso/login"), 302, "actual DF initiate")
    query = {
        key: value[0] for key, value in parse_qs(urlsplit(begin.headers["location"]).query).items()
    }
    callback = check(
        await zens.post("/api/v1/oauth/authorize", headers=auth, json=query),
        200,
        "actual Go authorization",
    ).json()["redirect_to"]
    parsed = urlsplit(callback)
    if (parsed.scheme, parsed.hostname, parsed.port) != (
        browser.base_url.scheme,
        browser.base_url.host,
        browser.base_url.port,
    ):
        raise RuntimeError("synthetic callback origin mismatch")
    check(await browser.get(callback), 302, "actual DF callback")
    check(await browser.get("/api/v1/me"), 200, "actual DF session")


async def land_file(
    db: Database,
    settings: Settings,
    browser: httpx.AsyncClient,
    tenant: UUID,
    owner: UUID,
    key: str,
    csv: bytes,
) -> UUID:
    names = CookieNames.for_public_url(str(settings.public_url))
    principal = await resolve_session(db, browser.cookies[names.session])
    if not (principal.tenant_id == tenant and principal.user_id == owner):
        raise AssertionError("P114 probe check at original line 138 failed")
    source = await FileHttpSources(db, settings).create(
        principal, SourceDefinition(key, "Synthetic P114 " + key, "file", {})
    )
    csrf = {"x-csrf-token": browser.cookies[names.csrf]}
    upload = check(
        await browser.post(
            f"/api/v1/sources/{source.id}/files",
            headers=csrf,
            files={
                "file": (key + ".csv", csv, "text/csv"),
                "options": (None, json.dumps({"delimiter": ","})),
            },
        ),
        202,
        "actual uploaded source",
    ).json()
    version = UUID(upload["file_version_id"])

    async def ingested() -> bool:
        async with db.in_tenant(tenant) as tx:
            return bool(
                await tx.fetchval(
                    "SELECT status='ready' FROM df.file_versions WHERE id=$1", version
                )
            )

    await wait_for("actual worker file ingest", ingested, 90)
    check(
        await browser.post(
            f"/api/v1/file-versions/{version}/land",
            headers=csrf,
            json={"sheets": [{"name": "CSV", "table_name": key}]},
        ),
        202,
        "actual file landing",
    )

    async def landed() -> Row | None:
        async with db.in_tenant(tenant) as tx:
            return await tx.fetchrow(
                "SELECT id,physical::text FROM df.datasets WHERE space='raw' AND name=$1", key
            )

    dataset = await wait_for("actual worker immutable parquet", landed, 90)
    if not (dataset is not None):
        raise AssertionError("P114 probe check at original line 183 failed")
    # Explicit actual registered immutable file proof, not a fabricated path.
    physical = json.loads(dataset["physical"])
    path = Path(settings.data_dir) / physical["path"]
    if not (path.is_file() and not path.stat().st_mode & 0o222):
        raise AssertionError("P114 probe check at original line 187 failed")
    if not (isinstance(dataset["id"], UUID)):
        raise AssertionError("P114 probe check at original line 188 failed")
    return dataset["id"]


async def body(meta: MetaDb, zens_url: str, df_url: str, ext: Path, data: Path) -> None:
    data.mkdir(exist_ok=False)
    for child in ("files", "incoming", "lake", "tmp/worker"):
        (data / child).mkdir(parents=True)
    async with httpx.AsyncClient(
        base_url=zens_url,
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(60, connect=5),
    ) as zens:
        auth = await login(zens)
        me = check(await zens.get("/api/v1/me", headers=auth), 200, "actual owner profile").json()
        tenant = UUID(me["tenant"]["id"])
        owner = UUID(me["user"]["id"])
        check(
            await zens.post("/api/v1/packs/equipment-maintenance/install", headers=auth),
            200,
            "actual equipment pack installation",
        )
        pairing_code = check(
            await zens.post(
                "/api/v1/extensions/pairing-codes",
                headers=auth,
                json={
                    "name": "Synthetic P114 probe",
                    "scopes": list(SCOPES),
                    "private_network": True,
                },
            ),
            201,
            "actual single-use pairing code",
        ).json()["pairing_code"]
        common = base_env(
            meta.app_dsn,
            meta.owner_dsn,
            DF_PUBLIC_URL=df_url,
            DF_ZENS_URL=zens_url,
            DF_ENGINE_MEMORY_BUDGET="1GiB",
        )
        loaded = load_settings(
            common
            | {
                "DF_CALLBACK_URL": df_url,
                "DF_PAIRING_CODE": pairing_code,
            },
            Role.SERVER,
        )
        settings = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(data)})
        loaded_worker = load_settings(
            common
            | {
                "DF_CALLBACK_URL": df_url,
                "DF_WORKER_CONCURRENCY": "1",
                "DF_WORKER_TASK_MEMORY": "256MiB",
                "DF_WORKER_THREADS": "1",
            },
            Role.WORKER,
        )
        worker_settings = Settings(
            loaded_worker.role,
            {
                **loaded_worker.values,
                "DF_DATA_DIR": str(data),
            },
        )
        actual_cgroup = container_memory_mib()
        # Explicit synthetic fixture injection ONLY in this neutral harness;
        # the product runtime rejects actual missing cgroup for production.
        fixture_cgroup = 1280
        native = WorkerSnapshotSettings.from_settings(
            worker_settings, ext, container_limit_mib=fixture_cgroup
        )
        if not (native.budget_mib * 5 <= fixture_cgroup * 4):
            raise AssertionError("P114 probe check at original line 264 failed")
        concurrency = int(worker_settings.worker_concurrency)
        if not (concurrency == 1):
            raise AssertionError("P114 probe check at original line 266 failed")
        if not (concurrency * max(512, native.memory_mib + EXTRA_MEMORY_MIB) <= native.budget_mib):
            raise AssertionError("P114 probe check at original line 267 failed")
        db = await Database.open(meta.app_secret, max_size=12, application_name="p114-joint-probe")
        stop = asyncio.Event()
        server: uvicorn.Server | None = None
        bridge: BridgeRuntime | None = None
        tasks: list[asyncio.Task[None]] = []
        runtime: Runtime | None = None
        try:
            await check_master_key(db, settings, create=True)
            readiness = Readiness(settings, db, Role.SERVER, data, ext_dir=ext)
            app = create_app(settings, db, readiness, web_root=Path(os.environ["P114_DF_WEB"]))
            bridge = BridgeRuntime(db, settings, app, None)
            registry = Registry()
            register_files(registry, data, ext)
            reader = FileAdmissionReader(data)
            coordinator = MasterSyncCoordinator(
                db, target_factory(bridge.master_target), reader, admission=reader
            )
            app.state.master_sync_coordinator = coordinator

            async def ready() -> bool:
                return await master_runtime.master_available(db, settings)

            app.state.master_sync_available = ready
            original_cgroup = master_runtime.container_memory_mib
            try:
                master_runtime.container_memory_mib = lambda: fixture_cgroup
                worker_id = master_runtime.register_shared_master_worker(
                    registry, db, worker_settings, ext
                )
            finally:
                master_runtime.container_memory_mib = original_cgroup
            if not (worker_id.endswith(":master-file-v1")):
                raise AssertionError("P114 probe check at original line 297 failed")
            if not (
                set(registry.kinds())
                == {
                    "file_ingest",
                    "master_sync",
                    "export_run",
                    "audit_export_run",
                }
            ):
                raise AssertionError("P114 probe check at original line 298 failed")
            runtime = Runtime(
                db,
                worker_settings,
                SYSTEM_CLOCK,
                role="worker",
                registry=registry,
                worker_id=worker_id,
                claim_interval=0.1,
            )
            if not (runtime.executor.concurrency == 1):
                raise AssertionError("P114 probe check at original line 313 failed")
            port = urlsplit(df_url).port
            if not (port is not None):
                raise AssertionError("P114 probe check at original line 315 failed")
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    host="127.0.0.1",
                    port=port,
                    lifespan="off",
                    log_level="warning",
                    access_log=False,
                )
            )
            tasks.extend(
                [
                    asyncio.create_task(server.serve()),
                    asyncio.create_task(
                        bridge.run(stop, lambda: server is not None and server.started)
                    ),
                    asyncio.create_task(runtime.run(stop)),
                ]
            )

            async def paired() -> bool:
                if bridge is None or bridge.paired is None:
                    return False
                async with db.in_tenant(tenant) as tx:
                    return bool(
                        await tx.fetchval(
                            "SELECT EXISTS(SELECT 1 FROM df.org_members "
                            "WHERE id=$1 AND status='active')",
                            owner,
                        )
                    )

            await wait_for("actual late pairing and org mirror", paired, 90)
            await bridge.refresh()
            async with db.in_tenant(tenant) as tx:
                installation_id = await tx.fetchval(
                    "SELECT installation_id FROM df.zens_installations"
                )
            if not (isinstance(installation_id, UUID)):
                raise AssertionError("P114 probe check at original line 354 failed")
            # 16 §16.3.7: scope alone grants no object rights. The synthetic
            # owner explicitly creates a least-privilege business role and
            # binds it to the actual extension service account (not a member).
            role_key = "master_probe_writer"
            check(
                await zens.post(
                    "/api/v1/roles",
                    headers=auth,
                    json={
                        "key": role_key,
                        "name": "Synthetic master writer",
                    },
                ),
                201,
                "actual least privilege role creation",
            )
            role_url = f"/api/v1/roles/{role_key}/permissions"
            permissions = check(
                await zens.get(role_url, headers=auth),
                200,
                "actual role permission version",
            ).json()
            permissions["features"] = []
            permissions["objects"] = {
                "equipment": {
                    "actions": ["view", "create", "edit"],
                    "read_scope": {"mode": "all"},
                    "write_scope": {"mode": "all"},
                }
            }
            check(
                await zens.put(role_url, headers=auth, json=permissions),
                200,
                "actual bounded equipment role permissions",
            )
            extension_url = f"/api/v1/extensions/{installation_id}"
            check(
                await zens.put(
                    extension_url + "/service-account/roles",
                    headers=auth,
                    json={"roles": [role_key]},
                ),
                200,
                "actual service-account role binding",
            )
            await bridge.refresh()
            if not (await master_runtime.master_available(db, settings)):
                raise AssertionError("P114 probe check at original line 401 failed")
            target = await bridge.master_target(tenant)
            ontology_response = await target.ontology()
            obj = parse_ontology(ontology_response.get("doc"), "equipment")
            if obj.identity == ("code",) and not obj.identity_suspended:
                identity_mode = "identity"
            else:
                if obj.properties["code"].config.get("unique") is not True:
                    raise AssertionError("P114 probe check at original line 408 failed")
                identity_mode = "unique_property"
            if obj.properties["status"].type not in {"select", "radio"}:
                raise AssertionError("P114 probe check at original line 410 failed")
            if obj.properties["name"].type not in {"text", "name", "textarea"}:
                raise AssertionError("P114 probe check at original line 411 failed")

            async def submit(dataset: UUID, key: str, expected: str) -> UUID:
                spec = MappingSpec(
                    tenant,
                    uuid4(),
                    key,
                    "Synthetic master mapping",
                    dataset,
                    "equipment",
                    identity_mode,
                    (IdentityPart("code", "code"),),
                    (
                        FieldMapping("name", "name"),
                        FieldMapping("status", constant="运行", has_constant=True),
                    ),
                    owner,
                    enabled=True,
                )
                if expected == "failed":
                    try:
                        await coordinator.save(spec, owner, {"type": "manual"})
                    except MappingError as exc:
                        if not (exc.code == "source_too_large"):
                            raise AssertionError(
                                "P114 probe check at original line 434 failed"
                            ) from None
                    else:
                        raise AssertionError("actual metadata admission accepted 10001 rows")
                    # In this synthetic DB only, deliberately understate row
                    # estimate to verify worker complete-read defense in depth.
                    async with db.in_tenant(tenant) as tx:
                        await tx.execute(
                            "UPDATE df.datasets SET row_estimate=1 WHERE id=$1", dataset
                        )
                await coordinator.save(spec, owner, {"type": "manual"})
                if not (await master_runtime.master_available(db, settings)):
                    raise AssertionError("P114 probe check at original line 444 failed")
                submitted = await coordinator.enqueue_run(tenant, owner, spec.id)

                async def finished() -> Row | None:
                    async with db.in_tenant(tenant) as tx:
                        return await tx.fetchrow(
                            """SELECT r.status,r.error_code,r.sent,r.created,j.status AS job_status
                               FROM df.master_sync_runs r JOIN df.df_jobs j ON j.id=r.job_id
                               WHERE r.id=$1 AND r.status IN ('succeeded','failed')
                               AND j.status IN ('done','failed')""",
                            submitted.run_id,
                        )

                result = await wait_for("actual master coordinator terminal state", finished, 90)
                if not (result is not None):
                    raise AssertionError("P114 probe check at original line 458 failed")
                if not (result["status"] == expected):
                    raise AssertionError("P114 probe check at original line 459 failed")
                async with db.in_tenant(tenant) as tx:
                    job_status = result["job_status"]
                    if expected == "succeeded":
                        if not (result["sent"] == result["created"] == 2):
                            raise AssertionError("P114 probe check at original line 463 failed")
                        if not (job_status == "done"):
                            raise AssertionError("P114 probe check at original line 464 failed")
                        if not (
                            await tx.fetchval(
                                "SELECT count(*) FROM df.audit_log "
                                "WHERE action='master_sync.source_read' AND target_id=$1",
                                str(spec.id),
                            )
                            == 1
                        ):
                            raise AssertionError("P114 probe check at original line 465 failed")
                    else:
                        if not (result["sent"] == 0 and result["error_code"] == "source_too_large"):
                            raise AssertionError("P114 probe check at original line 474 failed")
                        if not (job_status == "failed"):
                            raise AssertionError("P114 probe check at original line 475 failed")
                        if not (
                            await tx.fetchval(
                                "SELECT count(*) FROM df.master_sync_state WHERE master_sync_id=$1",
                                spec.id,
                            )
                            == 0
                        ):
                            raise AssertionError("P114 probe check at original line 476 failed")
                if not (
                    not (data / "tmp" / "worker" / str(tenant) / str(submitted.job_id)).exists()
                ):
                    raise AssertionError("P114 probe check at original line 483 failed")
                return spec.id

            codes = ["dfmaster_" + uuid4().hex[:8], "dfmaster_" + uuid4().hex[:8]]
            async with httpx.AsyncClient(
                base_url=df_url, trust_env=False, follow_redirects=False
            ) as browser:
                await df_login(zens, auth, browser)
                first = await land_file(
                    db,
                    settings,
                    browser,
                    tenant,
                    owner,
                    "master_probe_ok",
                    (
                        "code,name,status\n"
                        + "\n".join(
                            f"{code},Synthetic master {i},运行" for i, code in enumerate(codes)
                        )
                        + "\n"
                    ).encode(),
                )
                names = CookieNames.for_public_url(str(settings.public_url))
                csrf = {"x-csrf-token": browser.cookies[names.csrf]}
                ds_url = "/api/v1/datasets/" + str(first)
                detail = check(
                    await browser.get(ds_url), 200, "actual landed dataset detail"
                ).json()
                if not (detail["id"] == str(first) and "query" in detail["my_actions"]):
                    raise AssertionError("P114 probe check at original line 508 failed")
                found = {
                    column["name"] for column in detail["columns"] if column["my_rule"] == "visible"
                }
                if not ({"code", "name", "status"} <= found):
                    raise AssertionError("P114 probe check at original line 510 failed")
                review = check(
                    await browser.patch(
                        ds_url + "/columns",
                        headers=csrf,
                        json={
                            "if_updated_at": detail["updated_at"],
                            "policy_version": detail["policy_version"],
                            "source_config_version": detail["source_config_version"],
                            "columns": [
                                {
                                    "name": name,
                                    "sensitivity": "internal",
                                    "confirm_sensitivity": True,
                                }
                                for name in ("code", "name", "status")
                            ],
                        },
                    ),
                    200,
                    "actual owner reviewed file columns",
                ).json()
                if not (
                    all(
                        not col["sensitivity_pending"]
                        for col in review["columns"]
                        if col["name"] in ("code", "name", "status")
                    )
                ):
                    raise AssertionError("P114 probe check at original line 518 failed")
                # Browser receives only current session cookies from actual HTTP SSO,
                # via an anonymous pipe, not an on-disk state file, env, argv, or log.
                child = await asyncio.create_subprocess_exec(
                    os.environ["P114_NODE"],
                    str(R / "browser.cjs"),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    payload = {
                        "base": df_url,
                        "dataset": str(first),
                        "mode": identity_mode,
                        "sessionName": names.session,
                        "csrfName": names.csrf,
                        "session": browser.cookies[names.session],
                        "csrf": browser.cookies[names.csrf],
                    }
                    out, err = await asyncio.wait_for(
                        child.communicate(json.dumps(payload).encode()),
                        timeout=180,
                    )
                except TimeoutError:
                    child.kill()
                    await child.communicate()
                    raise
                print(err.decode(), end="")
                if not (child.returncode == 0):
                    raise AssertionError("P114 probe check at original line 542 failed")
                result = json.loads(out)
                mid = UUID(result["mapping_id"])
                rid = UUID(result["run_id"])
                async with db.in_tenant(tenant) as tx:
                    # Browser's observed success must agree with actual durable job and run.
                    row = await tx.fetchrow(
                        """SELECT r.status,r.sent,r.created,j.status AS job_status,r.master_sync_id
                           FROM df.master_sync_runs r JOIN df.df_jobs j ON j.id=r.job_id
                           WHERE r.id=$1""",
                        rid,
                    )
                    if not (row is not None and row["master_sync_id"] == mid):
                        raise AssertionError("P114 probe check at original line 552 failed")
                    if not (row["status"] == "succeeded" and row["job_status"] == "done"):
                        raise AssertionError("P114 probe check at original line 553 failed")
                    if not (row["sent"] == row["created"] == 2):
                        raise AssertionError("P114 probe check at original line 554 failed")
                print(
                    "PASS real Chromium static application and typed mapping create/confirm/run, "
                    "actual worker terminal rows",
                    flush=True,
                )
                async with db.in_tenant(tenant) as tx:
                    records = await tx.fetch(
                        "SELECT record_id FROM df.master_sync_state WHERE master_sync_id=$1", mid
                    )
                if not (len(records) == 2):
                    raise AssertionError("P114 probe check at original line 560 failed")
                remote_codes = set()
                for record in records:
                    actual = check(
                        await zens.get(
                            "/api/v1/records/" + str(record["record_id"]),
                            headers=auth,
                        ),
                        200,
                        "actual Go persisted record",
                    ).json()
                    remote_codes.add(actual["data"]["code"])
                if not (remote_codes == set(codes)):
                    raise AssertionError("P114 probe check at original line 572 failed")
                too_many_csv = (
                    "code,name\n"
                    + "".join(f"never_{i:05d},Synthetic overlimit\n" for i in range(10_001))
                ).encode()
                second = await land_file(
                    db, settings, browser, tenant, owner, "master_probe_large", too_many_csv
                )
                await submit(second, "master_probe_large", "failed")
            # Real extension-owner withdrawal, mirrored via the real bridge.
            # No stale sender may claim the removed scope after refresh.
            check(
                await zens.patch(
                    extension_url,
                    headers=auth,
                    json={
                        "scopes": [scope for scope in SCOPES if scope != "records.write"],
                    },
                ),
                200,
                "actual service scope withdrawal",
            )
            await bridge.refresh()
            try:
                await bridge.master_target(tenant)
            except BridgeError as exc:
                if not (exc.code == "permission_denied"):
                    raise AssertionError("P114 probe check at original line 598 failed") from None
            else:
                raise AssertionError("revoked target scope still admitted")
            try:
                async with worker_target(db, worker_settings, tenant):
                    raise AssertionError("worker target admitted revoked scope")
            except BridgeError as exc:
                if not (exc.code == "permission_denied"):
                    raise AssertionError("P114 probe check at original line 605 failed") from None
            peak_rss_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
            if not (peak_rss_mib <= native.budget_mib):
                raise AssertionError("P114 probe check at original line 607 failed")
            print(
                "PASS actual Go pair/JWKS/org, real DF SSO/upload/land/reader/worker, "
                "one real Go upsert batch and persisted two records; "
                "actual metadata rejects 10001, worker after synthetic understated row count "
                "rejects complete scan, scope withdrawal denied; "
                "actual Go POST count checked separately",
                flush=True,
            )
            print(
                f"OBS synthetic single-slot combined-process peak RSS {peak_rss_mib:.1f} MiB; "
                f"configured worker budget {native.budget_mib} MiB; "
                f"fixture_cgroup={fixture_cgroup}; actual_cgroup={actual_cgroup}; "
                "not production admission",
                flush=True,
            )
        finally:
            stop.set()
            if server is not None:
                server.should_exit = True
            for task in tasks:
                try:
                    await asyncio.wait_for(task, 30)
                except TimeoutError:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            if bridge is not None:
                await bridge.aclose()
            await db.close()


def main() -> None:
    if not __debug__:
        raise RuntimeError("synthetic probe must retain test assertions")
    if os.environ.get("P114_SYNTHETIC_CONFIRM") != "YES":
        raise RuntimeError("only an explicitly confirmed isolated synthetic probe is permitted")
    zens_url = loopback_origin(os.environ["P114_ZENS_ORIGIN"])
    df_url = loopback_origin(os.environ["P114_DF_ORIGIN"])
    if zens_url == df_url:
        raise RuntimeError("synthetic origins must be distinct")
    dsn = os.environ["P114_META_SUPER_DSN"]
    pg = urlsplit(dsn)
    if pg.scheme not in {"postgres", "postgresql"} or pg.hostname != "127.0.0.1" or pg.port is None:
        raise RuntimeError("only a dedicated loopback synthetic test PostgreSQL is permitted")
    ext = Path(os.environ["P114_EXTENSION_DIR"]).resolve(strict=True)
    if not ext.is_dir():
        raise RuntimeError("explicit verified extension directory required")
    data = Path(os.environ["P114_PROBE_DATA"]).resolve()
    run_root = Path(os.environ["P114_RUN_ROOT"]).resolve(strict=True)
    if data != run_root / "df-data" or data.exists():
        raise RuntimeError("synthetic probe data must be a new isolated directory")
    if (
        pg.port != int(os.environ["P114_META_PORT"])
        or pg.username != "postgres"
        or pg.path != "/postgres"
    ):
        raise RuntimeError("unexpected synthetic meta database")
    if not pg.password or len(pg.password) != 64:
        raise RuntimeError("ephemeral superuser password required")
    cluster = MetaCluster(dsn)
    with cluster.database(NS_OWNER) as meta:
        run(migrate.migrate(meta.owner_secret, "0.1.0-p114-joint"))
        run(body(meta, zens_url, df_url, ext, data))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Keep diagnostics useful without emitting URL/query/header values.
        import traceback

        frames = traceback.extract_tb(exc.__traceback__)
        where = " -> ".join(
            f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}" for frame in frames[-5:]
        )
        print(f"FAIL {type(exc).__name__} at {where}", flush=True)
        raise SystemExit(1) from None
