"""P1-17 typed source page routes; only actually available connectors execute."""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request, Response

from datafoundation.api.error_codes import ERROR_STATUS
from datafoundation.api.errors import ApiError
from datafoundation.api.routes import LOGIN, RouteSpec, current_principal, page_route
from datafoundation.audit.oplog import Actor, record
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Secret, Settings
from datafoundation.connect import postgres
from datafoundation.connect.egress import EgressDenied, EgressPolicy
from datafoundation.connect.file_http_source import FileHttpSources, SourceDefinition
from datafoundation.connect.http.reader import Reader
from datafoundation.connect.http.spec import SpecFailure, validate_spec
from datafoundation.connect.http.transport import HttpFailure
from datafoundation.connect.postgres import ProbeResult
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import SourceService, _active, _feature, _hash, _row
from datafoundation.connect.source import (
    DatabaseSource,
    PostgresConfig,
    SourceValidationError,
    parse_database_config,
)
from datafoundation.connect.source_projection import (
    DeleteConfirm,
    DraftTest,
    ImpactConfirm,
    ImpactItem,
    ImpactOut,
    LifecycleCounts,
    SavedTest,
    SourceIn,
    SourceOut,
    SourcePatch,
    SourcesOut,
    SummaryOut,
    TestOut,
    _sanitize_http,
    _slots,
    _source,
)
from datafoundation.policy.decision import PolicyError, decide, decide_resource
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database
from datafoundation.tenancy.principal import Principal

router = APIRouter(prefix="/api/v1")
_CREATE = RouteSpec(feature="df.source.manage", mutating=True)
_MANAGE = RouteSpec(feature="df.source.manage", resource=("source", "manage"), mutating=True)
_DISCOVER = RouteSpec(resource=("source", "discover"), mutating=False)
_IMPACT = RouteSpec(feature="df.source.manage", resource=("source", "manage"), mutating=False)
_SUPPORTED = {"postgresql", "http_api", "file"}
_ROWS = """SELECT s.id,s.key,s.name,s.type,s.description,s.config::text,s.allow_actions,
s.max_concurrency,s.query_timeout_seconds,s.lifecycle,s.connectivity_status,s.connectivity_category,
s.connectivity_checked_at,s.connectivity_config_version,s.discovery_status,s.discovered_at,
s.config_version,s.owner_id,s.created_by,s.created_at,s.updated_at,m.name AS owner_name,
c.updated_at AS credential_updated_at, actor.actor_id AS credential_actor,
last_d.seq AS last_seq,last_d.truncated AS last_truncated
FROM df.sources s
LEFT JOIN df.org_members m ON m.tenant_id=s.tenant_id AND m.id=s.owner_id
LEFT JOIN df.sealed_secrets c ON c.tenant_id=s.tenant_id AND c.owner_kind='source_credential'
    AND c.owner_id=s.id AND c.version=s.credential_version
LEFT JOIN LATERAL (SELECT d.seq,d.truncated FROM df.source_discoveries d
    WHERE d.tenant_id=s.tenant_id AND d.source_id=s.id ORDER BY d.seq DESC LIMIT 1) last_d ON true
LEFT JOIN LATERAL (SELECT a.actor_id FROM df.audit_log a WHERE a.tenant_id=s.tenant_id
    AND a.target_type='source' AND a.target_id=s.id::text AND a.actor_kind='member'
    AND (a.action='source.create' OR (a.action='source.update'
        AND a.detail->>'credential_changed'='true'))
    ORDER BY a.seq DESC LIMIT 1) actor ON true
WHERE s.lifecycle<>'deleted'
"""


class SourceCatalog:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db, self.settings = db, settings

    async def _visible(
        self, principal: Principal, id: UUID | None = None, *, created: bool = False
    ) -> list[SourceOut]:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await _active(tx, principal)
            if created:
                await _feature(tx, principal)
            snapshot = await load_snapshot_tx(tx, principal.tenant_id, principal.user_id, "web")
            now = await tx.fetchval("SELECT clock_timestamp()")
            # Same feature/active-member predicate as SourceService._feature,
            # but a nonmutating read under the fresh policy tenant lock.
            manage_feature = principal.has("df.source.manage") and await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.org_members m WHERE m.id=$1 AND m.status='active'
                AND (m.identity='owner' OR EXISTS(
                   SELECT 1 FROM df.feature_grants f WHERE 'df.source.manage'=ANY(f.features)
                   AND (f.role_key=m.identity OR f.role_key IN
                      (SELECT role_key FROM df.org_member_roles WHERE user_id=m.id)))))""",
                principal.user_id,
            )
            rows = await tx.fetch(
                _ROWS + " AND ($1::uuid IS NULL OR s.id=$1) ORDER BY s.id LIMIT 51", id
            )
            if len(rows) > 50:
                raise SourceConflict("source_state_invalid")
            visible = []
            for row in rows:
                discover = decide_resource(
                    snapshot.principal, "source", str(row["id"]), "discover", snapshot.grants, now
                )
                if discover or (
                    created and id == row["id"] and row["created_by"] == principal.user_id
                ):
                    manage = (
                        discover
                        and bool(manage_feature)
                        and decide_resource(
                            snapshot.principal,
                            "source",
                            str(row["id"]),
                            "manage",
                            snapshot.grants,
                            now,
                        )
                    )
                    visible.append(_source(row, can_discover=discover, can_manage=manage))
            return visible

    async def list(
        self,
        principal: Principal,
        *,
        lifecycle: str | None = None,
        kind: str | None = None,
        q: str = "",
        limit: int = 50,
        offset: int = 0,
        sort: str = "name",
        connectivity: Literal["unknown", "ok", "failed"] | None = None,
    ) -> SourcesOut:
        if (
            not 1 <= limit <= 200
            or offset < 0
            or len(q) > 200
            or sort not in ("name", "-updated_at")
        ):
            raise SourceConflict("validation_failed")
        rows = await self._visible(principal)
        needle = q.casefold()
        items = [
            row
            for row in rows
            if (lifecycle is None or row.lifecycle == lifecycle)
            and (kind is None or row.type == kind)
            and (connectivity is None or row.connectivity.status == connectivity)
            and (
                not needle
                or needle in row.name.casefold()
                or needle in row.key.casefold()
                or needle in row.description.casefold()
            )
        ]
        items.sort(
            key=(lambda row: (row.name.casefold(), str(row.id)))
            if sort == "name"
            else (lambda row: (-row.updated_at.timestamp(), str(row.id)))
        )
        return SourcesOut(items=items[offset : offset + limit], total=len(items))

    async def detail(self, principal: Principal, id: UUID, *, created: bool = False) -> SourceOut:
        rows = await self._visible(principal, id, created=created)
        if not rows:
            raise SourceConflict("source_not_found")
        return rows[0]

    async def summary(self, principal: Principal) -> SummaryOut:
        rows = await self._visible(principal)
        return SummaryOut(
            total=len(rows),
            by_lifecycle=LifecycleCounts(
                draft=sum(row.lifecycle == "draft" for row in rows),
                enabled=sum(row.lifecycle == "enabled" for row in rows),
                disabled=sum(row.lifecycle == "disabled" for row in rows),
            ),
            connectivity_failed=sum(row.connectivity.status == "failed" for row in rows),
            discovery_stale=sum(row.discovery.status == "stale" for row in rows),
        )

    async def _policy(self, principal: Principal, *, manage: bool = True) -> EgressPolicy:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await _active(tx, principal)
            if manage:
                await _feature(tx, principal)
            return await FileHttpSources(self.db, self.settings)._policy(tx)

    def _input(
        self, principal: Principal, body: SourceIn
    ) -> tuple[DatabaseSource | SourceDefinition, dict[str, Secret]]:
        if body.type not in _SUPPORTED:
            raise SourceConflict("source_type_unsupported")
        if body.owner_id is not None and body.owner_id != principal.user_id:
            raise SourceConflict("permission_denied")
        if body.network is not None and body.network != {"mode": "direct"}:
            raise SourceConflict("source_type_unsupported")
        credentials = {k: Secret(v.get_secret_value()) for k, v in body.credentials.items()}
        if any(
            not value.reveal() or len(value.reveal().encode()) > 16000
            for value in credentials.values()
        ):
            raise SourceConflict("credential_missing")
        concurrency = body.max_concurrency or (4 if body.type == "postgresql" else 2)
        if body.type == "postgresql":
            config = parse_database_config(
                "postgresql",
                "saas" if self.settings.deploy_mode == "saas" else "single",
                body.config,
            )
            if set(credentials) != {"password"} or len(credentials["password"].reveal()) > 512:
                raise SourceConflict("credential_missing")
            return DatabaseSource(
                body.key,
                body.name,
                "postgresql",
                config,
                body.description,
                body.allow_actions,
                concurrency,
                body.query_timeout_seconds,
            ), credentials
        if body.query_timeout_seconds != 30:
            # Stored timeout only supported by actual DB connector; don't
            # silently claim it applies to HTTP realtime or file operations.
            raise SourceConflict("validation_failed")
        if body.type == "file":
            if credentials:
                raise SourceConflict("credential_missing")
            kind: Literal["file", "http_api"] = "file"
        else:
            kind = "http_api"
            validate_spec(body.config)
            _, changed = _sanitize_http(body.config)
            if changed:
                raise SourceConflict("credential_missing")
            if set(credentials) != set(_slots("http_api", body.config)):
                raise SourceConflict("credential_missing")
        return SourceDefinition(
            body.key,
            body.name,
            kind,
            body.config,
            body.description,
            body.allow_actions,
            concurrency,
        ), credentials

    async def create(self, principal: Principal, body: SourceIn) -> SourceOut:
        policy = await self._policy(principal)
        spec, slots = self._input(principal, body)
        if isinstance(spec, DatabaseSource):
            view = await SourceService(
                self.db,
                self.settings.master_key,
                policy,
                previous=self.settings.master_key_previous,
            ).create(principal, spec, slots["password"])
        else:
            view = await FileHttpSources(self.db, self.settings).create(principal, spec, slots)
        return await self.detail(principal, view.id, created=True)

    async def patch(self, principal: Principal, id: UUID, body: SourcePatch) -> SourceOut:
        changes = body.model_fields_set - {"config_version", "if_updated_at"}
        if not changes or any(getattr(body, k) is None for k in changes):
            raise SourceConflict("validation_failed")
        # Existing transactional services support one credential rotation or
        # a config change, never a sequence of partially committed writes.
        if "credentials" in changes and changes != {"credentials"}:
            raise SourceConflict("validation_failed")
        policy = await self._policy(principal)
        service = SourceService(
            self.db, self.settings.master_key, policy, previous=self.settings.master_key_previous
        )
        files = FileHttpSources(self.db, self.settings)
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await service._permission(tx, principal, id, manage=True)
            row = await _row(tx, id, locked=True)
            if row["config_version"] != body.config_version:
                raise SourceConflict("source_version_conflict")
            if body.if_updated_at is not None and row["updated_at"] != body.if_updated_at:
                raise SourceConflict("version_conflict")
            kind = row["type"]
            if kind not in _SUPPORTED:
                raise SourceConflict("source_type_unsupported")
            common = {"name", "description", "max_concurrency"}
            if changes <= common:
                # Field-specific SQL under the source row lock, no accidental
                # metadata overwrite by a stale full definition.
                name = body.name if "name" in changes else row["name"]
                if not isinstance(name, str) or name != name.strip():
                    raise SourceConflict("validation_failed")
                if await tx.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM df.sources WHERE lower(name)=lower($1) "
                    "AND lifecycle<>'deleted' AND id<>$2)",
                    name,
                    id,
                ):
                    raise SourceConflict("source_name_taken")
                await tx.execute(
                    """UPDATE df.sources SET name=$2,description=$3,max_concurrency=$4,
                    updated_at=clock_timestamp() WHERE id=$1""",
                    id,
                    name,
                    body.description if "description" in changes else row["description"],
                    body.max_concurrency
                    if "max_concurrency" in changes
                    else row["max_concurrency"],
                )
                await service._audit(
                    tx, principal, id, "source.update", config_version=body.config_version
                )
                metadata_only = True
            else:
                metadata_only = False
            config = json.loads(row["config"])
        if metadata_only:
            return await self.detail(principal, id)
        if "credentials" in changes:
            slots = {k: Secret(v.get_secret_value()) for k, v in (body.credentials or {}).items()}
            if any(
                not value.reveal() or len(value.reveal().encode()) > 16000
                for value in slots.values()
            ):
                raise SourceConflict("credential_missing")
            if kind == "postgresql":
                if set(slots) != {"password"} or len(slots["password"].reveal()) > 512:
                    raise SourceConflict("credential_missing")
                await service.replace_credential(
                    principal, id, body.config_version, slots["password"]
                )
            elif kind == "http_api":
                if set(slots) != set(_slots(kind, config)):
                    raise SourceConflict("credential_missing")
                await files.replace_http_slots(principal, id, body.config_version, slots)
            else:
                raise SourceConflict("source_type_unsupported")
        elif kind == "postgresql":
            # Existing update performs a real enabled probe with two CAS checks,
            # including the initial metadata stamp captured by this adapter.
            spec = DatabaseSource(
                row["key"],
                body.name if body.name is not None else row["name"],
                "postgresql",
                parse_database_config(
                    "postgresql",
                    "saas" if self.settings.deploy_mode == "saas" else "single",
                    body.config if body.config is not None else config,
                ),
                body.description if body.description is not None else row["description"],
                body.allow_actions if body.allow_actions is not None else row["allow_actions"],
                body.max_concurrency
                if body.max_concurrency is not None
                else row["max_concurrency"],
                body.query_timeout_seconds
                if body.query_timeout_seconds is not None
                else row["query_timeout_seconds"],
            )
            await service.update(
                principal, id, body.config_version, spec, expected_updated_at=row["updated_at"]
            )
        elif kind == "http_api" and changes == {"config"} and body.config is not None:
            # Existing HTTP config editing is draft/disabled only, with
            # immutable auth slots and pinned-address validation.
            validate_spec(body.config)
            _, redacted = _sanitize_http(body.config)
            if redacted:
                raise SourceConflict("credential_missing")
            await files.update_http_config(principal, id, body.config_version, body.config)
        else:
            raise SourceConflict("source_state_invalid")
        return await self.detail(principal, id)

    async def impact(self, principal: Principal, id: UUID) -> ImpactOut:
        policy = await self._policy(principal)
        service = SourceService(
            self.db, self.settings.master_key, policy, previous=self.settings.master_key_previous
        )
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await service._permission(tx, principal, id, manage=True)
            snapshot = await load_snapshot_tx(tx, principal.tenant_id, principal.user_id, "web")
            now = await tx.fetchval("SELECT clock_timestamp()")
            # Exact stable direct dependency set consumed by SourceService._impact.
            # No downstream traversal/cascade is claimed. Every dependency blocks.
            refs = await tx.fetch(
                """SELECT 'dataset' AS kind,id,space||'.'||name AS name
                FROM df.datasets WHERE source_id=$1
                UNION ALL SELECT 'action',id,name FROM df.actions WHERE source_id=$1
                UNION ALL SELECT 'file_version',id,NULL FROM df.file_versions WHERE source_id=$1
                UNION ALL SELECT 'discovery',id,NULL FROM df.source_discoveries WHERE source_id=$1
                  AND status='running'
                UNION ALL SELECT 'job',id,NULL FROM df.df_jobs WHERE target_id=$1
                  AND status IN ('pending','running')
                ORDER BY kind,id LIMIT 5001""",
                id,
            )
            if len(refs) > 5000:
                raise SourceConflict("source_in_use")
            digest = _hash([[r["kind"], str(r["id"])] for r in refs])[:16]
            datasets = {d.id: d for d in snapshot.datasets}
            items = []
            for ref in refs:
                visible = False
                if ref["kind"] == "dataset" and (ds := datasets.get(ref["id"])) is not None:
                    visible = decide(
                        snapshot.principal, ds, "discover", snapshot.grants, now
                    ).discoverable
                elif ref["kind"] == "action":
                    visible = decide_resource(
                        snapshot.principal,
                        "action",
                        str(ref["id"]),
                        "discover",
                        snapshot.grants,
                        now,
                    )
                # Source management authorizes knowing deletion is blocked,
                # not the identity of undiscoverable downstream resources.
                items.append(
                    ImpactItem(
                        kind=ref["kind"],
                        id=ref["id"] if visible else None,
                        name=ref["name"] if visible else None,
                        effect="blocked",
                    )
                )
            return ImpactOut(impact_digest=digest, items=items, total=len(refs), blocked=bool(refs))

    async def disable(self, principal: Principal, id: UUID, body: ImpactConfirm) -> SourceOut:
        policy = await self._policy(principal)
        service = SourceService(
            self.db, self.settings.master_key, policy, previous=self.settings.master_key_previous
        )
        # Conservative: only truly dependency-free sources can be changed.
        # Existing HTTP-specific dataset pause is not exposed here until
        # indirect dependency handling is complete.
        await service.disable(principal, id, body.impact_digest)
        return await self.detail(principal, id)

    async def delete(self, principal: Principal, id: UUID, body: DeleteConfirm) -> None:
        if body.delete_data:
            raise SourceConflict("source_in_use")
        policy = await self._policy(principal)
        service = SourceService(
            self.db, self.settings.master_key, policy, previous=self.settings.master_key_previous
        )
        await service.delete(principal, id, body.impact_digest)

    async def _saved_kind(self, principal: Principal, id: UUID, policy: EgressPolicy) -> str:
        service = SourceService(
            self.db, self.settings.master_key, policy, previous=self.settings.master_key_previous
        )
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await service._permission(tx, principal, id, manage=True)
            row = await _row(tx, id)
            return str(row["type"])

    async def _reserve_pg_test(
        self, principal: Principal, id: UUID | None, policy: EgressPolicy
    ) -> None:
        service = SourceService(
            self.db, self.settings.master_key, policy, previous=self.settings.master_key_previous
        )
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await _active(tx, principal)
            await _feature(tx, principal)
            if id is not None:
                await service._permission(tx, principal, id, manage=True)
            action = "source.test.request" if id else "source.test.draft"
            attempts = await tx.fetchval(
                """SELECT count(*) FROM df.audit_log WHERE action=$1
                AND occurred_at>clock_timestamp()-interval '60 seconds'
                AND (($2::uuid IS NOT NULL AND target_id=$2::text)
                 OR ($2::uuid IS NULL AND actor_id=$3))""",
                action,
                id,
                str(principal.user_id),
            )
            if attempts >= 6:
                raise SourceConflict("too_many_requests")
            await record(
                tx,
                tenant_id=principal.tenant_id,
                actor=Actor("member", str(principal.user_id), principal.name),
                action=action,
                target_type="source",
                target_id=str(id) if id else "",
            )

    async def saved_test(
        self, principal: Principal, id: UUID, params: dict[str, Any]
    ) -> ProbeResult:
        policy = await self._policy(principal)
        kind = await self._saved_kind(principal, id, policy)
        if kind == "postgresql":
            if params:
                raise SourceConflict("validation_failed")
            await self._reserve_pg_test(principal, id, policy)
            return await SourceService(
                self.db,
                self.settings.master_key,
                policy,
                previous=self.settings.master_key_previous,
            ).test(principal, id)
        if kind == "http_api":
            service = FileHttpSources(self.db, self.settings)
            async with self.db.in_tenant(principal.tenant_id) as tx:
                await service._sources._permission(tx, principal, id, manage=True)
                config = json.loads((await _row(tx, id))["config"])
                endpoint = next(
                    (
                        ep
                        for ep in config.get("read_endpoints", [])
                        if ep["key"] == config.get("test_endpoint")
                    ),
                    None,
                )
                if endpoint is None or (endpoint["method"] != "GET" and not endpoint.get("safe")):
                    raise SourceConflict("source_test_failed")
            return await service.test_http(principal, id, params)
        if kind == "file":
            # File connectivity is established by actual ingestion. This read
            # reports current verified file status, not imaginary network I/O.
            if params:
                raise SourceConflict("validation_failed")
            async with self.db.in_tenant(principal.tenant_id) as tx:
                await SourceService(
                    self.db,
                    self.settings.master_key,
                    policy,
                    previous=self.settings.master_key_previous,
                )._permission(tx, principal, id, manage=True)
                row = await _row(tx, id)
                ready = await tx.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM df.file_versions WHERE source_id=$1 "
                    "AND status='ready')",
                    id,
                )
                ok = bool(
                    ready
                    and row["connectivity_status"] == "ok"
                    and row["connectivity_config_version"] == row["config_version"]
                )
            return ProbeResult(ok, "ok" if ok else "protocol_error", (), "", 0, SYSTEM_CLOCK.now())
        raise SourceConflict("source_type_unsupported")

    async def draft_test(self, principal: Principal, body: DraftTest) -> ProbeResult:
        policy = await self._policy(principal)
        spec, slots = self._input(principal, body)
        await self._reserve_pg_test(principal, None, policy)
        if isinstance(spec, DatabaseSource):
            if not isinstance(spec.config, PostgresConfig) or body.params:
                raise SourceConflict("validation_failed")
            result = await postgres.probe_postgres(
                spec.config, slots["password"], policy, allow_actions=spec.allow_actions
            )
            if await self._policy(principal) != policy:
                raise SourceConflict("permission_denied")
            return result
        if spec.kind == "file":
            return ProbeResult(False, "protocol_error", (), "", 0, SYSTEM_CLOCK.now())
        config = copy.deepcopy(spec.config)
        candidate = next(
            (
                ep
                for ep in config.get("read_endpoints", [])
                if ep["key"] == config.get("test_endpoint")
            ),
            None,
        )
        if candidate is None or (candidate["method"] != "GET" and not candidate.get("safe")):
            raise SourceConflict("source_test_failed")
        candidate["max_pages"] = 1
        config["retry"] = {"max_attempts": 1}
        config["follow_redirects"] = {"max_hops": 0, "allowed_hosts": []}
        start = SYSTEM_CLOCK.now()
        try:
            async with asyncio.timeout(20):
                await Reader(config, slots, policy, concurrency=1).read(
                    candidate["key"], body.params, realtime=False, max_rows=1
                )
            category = "ok"
        except TimeoutError:
            category = "timeout"
        except HttpFailure as exc:
            category = exc.category
        except SpecFailure:
            category = "protocol_error"
        # No persisted source/credential/config change, even on success.
        end = SYSTEM_CLOCK.now()
        if await self._policy(principal) != policy:
            raise SourceConflict("permission_denied")
        return ProbeResult(
            category == "ok",
            category,
            (),
            "",
            max(0, int((end - start).total_seconds() * 1000)),
            end,
        )

    async def enable(self, principal: Principal, id: UUID) -> SourceOut:
        policy = await self._policy(principal)
        kind = await self._saved_kind(principal, id, policy)
        if kind == "postgresql":
            await SourceService(
                self.db,
                self.settings.master_key,
                policy,
                previous=self.settings.master_key_previous,
            ).enable(principal, id)
        elif kind in ("http_api", "file"):
            await FileHttpSources(self.db, self.settings).enable(principal, id)
        else:
            raise SourceConflict("source_type_unsupported")
        return await self.detail(principal, id)


def _service(request: Request) -> SourceCatalog:
    return SourceCatalog(request.app.state.db, request.app.state.settings)


def _error(
    exc: SourceConflict | SourceValidationError | SpecFailure | EgressDenied | PolicyError,
) -> ApiError:
    if isinstance(exc, EgressDenied):
        code = "egress_blocked"
    elif isinstance(exc, (SourceValidationError, SpecFailure)):
        code = exc.code
    else:
        code = str(exc)
    if code in ("source_version_conflict", "source_version_or_lifecycle_conflict"):
        code = "source_state_invalid"
    return ApiError(code if code in ERROR_STATUS else "permission_denied")


def _test(result: ProbeResult) -> TestOut:
    return TestOut(
        ok=result.ok,
        category=result.category,
        message="连接测试通过" if result.ok else "连接或文件测试未通过",
        warnings=list(result.warnings),
        server_version=result.server_version,
        latency_ms=result.latency_ms,
        checked_at=result.checked_at,
    )


@page_route(router, "GET", "/sources", spec=LOGIN, response_model=SourcesOut)
async def list_sources(
    request: Request,
    lifecycle: Literal["draft", "enabled", "disabled"] | None = None,
    type: str | None = None,
    q: str = "",
    limit: int = 50,
    offset: int = 0,
    sort: str = "name",
    connectivity: Literal["unknown", "ok", "failed"] | None = None,
) -> SourcesOut:
    try:
        return await _service(request).list(
            current_principal(request),
            lifecycle=lifecycle,
            kind=type,
            q=q,
            limit=limit,
            offset=offset,
            sort=sort,
            connectivity=connectivity,
        )
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None


@page_route(router, "GET", "/sources/summary", spec=LOGIN, response_model=SummaryOut)
async def source_summary(request: Request) -> SummaryOut:
    try:
        return await _service(request).summary(current_principal(request))
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None


@page_route(router, "POST", "/sources", spec=_CREATE, status_code=201, response_model=SourceOut)
async def create_source(request: Request, body: SourceIn) -> SourceOut:
    try:
        return await _service(request).create(current_principal(request), body)
    except (SourceConflict, SourceValidationError, SpecFailure, EgressDenied, PolicyError) as exc:
        raise _error(exc) from None


@page_route(router, "POST", "/sources/test", spec=_CREATE, response_model=TestOut)
async def test_draft_source(request: Request, body: DraftTest) -> TestOut:
    try:
        return _test(await _service(request).draft_test(current_principal(request), body))
    except (SourceConflict, SourceValidationError, SpecFailure, EgressDenied, PolicyError) as exc:
        raise _error(exc) from None


@page_route(router, "GET", "/sources/{id}", spec=_DISCOVER, response_model=SourceOut)
async def get_source(request: Request, id: UUID) -> SourceOut:
    try:
        return await _service(request).detail(current_principal(request), id)
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None


@page_route(router, "POST", "/sources/{id}/test", spec=_MANAGE, response_model=TestOut)
async def test_saved_source(request: Request, id: UUID, body: SavedTest | None = None) -> TestOut:
    try:
        return _test(
            await _service(request).saved_test(
                current_principal(request), id, body.params if body else {}
            )
        )
    except (SourceConflict, SourceValidationError, SpecFailure, EgressDenied, PolicyError) as exc:
        raise _error(exc) from None


@page_route(router, "POST", "/sources/{id}/enable", spec=_MANAGE, response_model=SourceOut)
async def enable_source(request: Request, id: UUID) -> SourceOut:
    try:
        return await _service(request).enable(current_principal(request), id)
    except (SourceConflict, SourceValidationError, SpecFailure, EgressDenied, PolicyError) as exc:
        raise _error(exc) from None


@page_route(router, "PATCH", "/sources/{id}", spec=_MANAGE, response_model=SourceOut)
async def patch_source(request: Request, id: UUID, body: SourcePatch) -> SourceOut:
    try:
        return await _service(request).patch(current_principal(request), id, body)
    except (SourceConflict, SourceValidationError, SpecFailure, EgressDenied, PolicyError) as exc:
        raise _error(exc) from None


@page_route(router, "GET", "/sources/{id}/impact", spec=_IMPACT, response_model=ImpactOut)
async def source_impact(request: Request, id: UUID) -> ImpactOut:
    try:
        return await _service(request).impact(current_principal(request), id)
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None


async def _impact_error(request: Request, id: UUID, exc: SourceConflict | PolicyError) -> ApiError:
    if str(exc) in ("impact_changed", "source_in_use"):
        try:
            impact = await _service(request).impact(current_principal(request), id)
            return ApiError(str(exc), details=impact.model_dump(mode="json"))
        except (SourceConflict, PolicyError):
            pass
    return _error(exc)


@page_route(router, "POST", "/sources/{id}/disable", spec=_MANAGE, response_model=SourceOut)
async def disable_source(request: Request, id: UUID, body: ImpactConfirm) -> SourceOut:
    try:
        return await _service(request).disable(current_principal(request), id, body)
    except (SourceConflict, PolicyError) as exc:
        raise await _impact_error(request, id, exc) from None


@page_route(
    router, "DELETE", "/sources/{id}", spec=_MANAGE, status_code=204, response_class=Response
)
async def delete_source(request: Request, id: UUID, body: DeleteConfirm) -> Response:
    try:
        await _service(request).delete(current_principal(request), id, body)
        return Response(status_code=204)
    except (SourceConflict, PolicyError) as exc:
        raise await _impact_error(request, id, exc) from None
