"""Export admission and one-time requester-session download repository.

Not a route or worker registration. Query export must be independently
reauthorized before execution; do not reuse a console's cached rows.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Literal
from uuid import UUID

from datafoundation.gateway.rewrite import Rewritten, rewrite
from datafoundation.gateway.service import QueryService, _active_session, _current_catalog
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database, Tx
from datafoundation.tenancy.principal import Principal

from .files import MAX_ROWS, open_artifact


class ExportNotFound(RuntimeError):
    def __init__(self) -> None:
        super().__init__("export_not_found")


@dataclass(frozen=True)
class ExportAdmission:
    plan: Rewritten = field(repr=False)
    session_id: UUID
    policy_version: int
    authz_version: int


async def authorize_query_export(
    service: QueryService, tx: Tx, principal: Principal, sql: str
) -> ExportAdmission:
    """Synchronous submit/re-execution authorization; never sends SQL to engine."""
    await _active_session(tx, principal, "sql")
    snapshot = await load_snapshot_tx(tx, principal.tenant_id, principal.user_id, "sql")
    if service.publisher is not None:
        await service.publisher.refresh(tx, principal.tenant_id, snapshot)
    mounted = service.registry.snapshot(principal.tenant_id)
    catalog = await _current_catalog(tx, snapshot, mounted)
    plan = rewrite(
        sql,
        catalog,
        snapshot.principal,
        snapshot.grants,
        service.clock.now(),
        purpose="export",
        max_rows=MAX_ROWS,
    )
    return ExportAdmission(
        plan,
        principal.session_id,
        snapshot.principal.policy_version,
        snapshot.principal.authz_version,
    )


@dataclass(frozen=True)
class DownloadLink:
    token: str = field(repr=False)
    expires_at: datetime


async def _session_versions(tx: Tx, p: Principal) -> tuple[int, int]:
    snapshot = await load_snapshot_tx(tx, p.tenant_id, p.user_id, "sql")
    await _active_session(tx, p, "sql", lock_session=True)
    return snapshot.principal.policy_version, snapshot.principal.authz_version


async def _download_scope(tx: Tx, p: Principal, export_id: UUID) -> tuple[int, int, str]:
    # Select kind from the actual requester/tenant row, never from the URL.
    kind = await tx.fetchval(
        "SELECT kind FROM df.exports WHERE tenant_id=$1 AND requested_by=$2 AND id=$3",
        p.tenant_id,
        p.user_id,
        export_id,
    )
    if kind == "query":
        policy, authz = await _session_versions(tx, p)
    elif kind in {"audit_access", "audit_operations"} and p.has("df.audit.view"):
        from datafoundation.audit.export_jobs import audit_scope

        policy, authz = await audit_scope(tx, p.tenant_id, p.user_id, p.session_id)
    else:
        raise ExportNotFound()
    return policy, authz, kind


async def issue_download(
    db: Database,
    root: Path,
    p: Principal,
    export_id: UUID,
) -> DownloadLink:
    """Atomically supersede prior token; only hash is persisted."""
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("ascii")).digest()
    try:
        async with db.in_tenant(p.tenant_id) as tx:
            policy, authz, kind = await _download_scope(tx, p, export_id)
            row = await tx.fetchrow(
                """UPDATE df.exports SET
                    download_token_hash=$7,
                    download_expires_at=LEAST(clock_timestamp()+interval '10 minutes',
                        finished_at+interval '24 hours')
                WHERE tenant_id=$1 AND requested_by=$2 AND id=$3
                  AND kind=$8 AND format IN ('csv','xlsx') AND status='succeeded'
                  AND spec->>'session_id'=$4 AND spec->>'policy_version'=$5
                  AND spec->>'authz_version'=$6 AND downloaded_at IS NULL
                  AND file_deleted_at IS NULL AND finished_at>clock_timestamp()-interval '24 hours'
                  AND file_path IS NOT NULL AND file_sha256 IS NOT NULL AND byte_size IS NOT NULL
                RETURNING download_expires_at,file_path,byte_size,file_sha256,format""",
                p.tenant_id,
                p.user_id,
                export_id,
                str(p.session_id),
                str(policy),
                str(authz),
                digest,
                kind,
            )
            if row is None or not _format_matches(row["format"], row["file_path"]):
                raise ExportNotFound()
        with await _verified_handle(
            root, p.tenant_id, row["file_path"], row["byte_size"], row["file_sha256"]
        ):
            pass
        if kind in {"audit_access", "audit_operations"}:
            async with db.in_tenant(p.tenant_id) as tx:
                if await _download_scope(tx, p, export_id) != (policy, authz, kind):
                    raise ExportNotFound()
        return DownloadLink(token, row["download_expires_at"])
    except Exception:
        raise ExportNotFound() from None


async def _verified_handle(
    root: Path, tenant: UUID, relative: str, size: int, digest: str
) -> BinaryIO:
    pending = asyncio.create_task(
        asyncio.to_thread(open_artifact, root, tenant, relative, size, digest)
    )
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        # Native file verification cannot be interrupted by asyncio cancellation.
        # Close a late successful handle rather than leaking a file descriptor.
        def close_late(done: asyncio.Task[BinaryIO]) -> None:
            if not done.cancelled() and done.exception() is None:
                done.result().close()

        pending.add_done_callback(close_late)
        raise


def _format_matches(format: object, path: object) -> bool:
    return isinstance(path, str) and format in ("csv", "xlsx") and path.endswith(f".{format}")


@dataclass(frozen=True)
class DownloadedFile:
    stream: BinaryIO = field(repr=False)
    format: Literal["csv", "xlsx"]


async def consume_download_file(
    db: Database,
    root: Path,
    p: Principal,
    export_id: UUID,
    token: str,
) -> DownloadedFile:
    """Atomically burn token before returning a verified immutable file handle.

    All denial cases intentionally have the same error. The caller owns the
    returned file handle. File verification runs outside the metadata tx.
    """
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            raise ExportNotFound()
        digest = hashlib.sha256(token.encode("ascii")).digest()
        async with db.in_tenant(p.tenant_id) as tx:
            policy, authz, kind = await _download_scope(tx, p, export_id)
            row = await tx.fetchrow(
                """UPDATE df.exports SET downloaded_at=clock_timestamp(),
                    download_token_hash=NULL,download_expires_at=NULL
                WHERE tenant_id=$1 AND requested_by=$2 AND id=$3
                  AND kind=$8 AND format IN ('csv','xlsx') AND status='succeeded'
                  AND spec->>'session_id'=$4 AND spec->>'policy_version'=$5
                  AND spec->>'authz_version'=$6 AND download_token_hash=$7
                  AND downloaded_at IS NULL AND download_expires_at>clock_timestamp()
                  AND file_deleted_at IS NULL AND finished_at>clock_timestamp()-interval '24 hours'
                  AND file_path IS NOT NULL AND file_sha256 IS NOT NULL AND byte_size IS NOT NULL
                RETURNING file_path,byte_size,file_sha256,format""",
                p.tenant_id,
                p.user_id,
                export_id,
                str(p.session_id),
                str(policy),
                str(authz),
                digest,
                kind,
            )
            if row is None or not _format_matches(row["format"], row["file_path"]):
                raise ExportNotFound()
        stream = await _verified_handle(
            root, p.tenant_id, row["file_path"], row["byte_size"], row["file_sha256"]
        )
        try:
            # Policy and session can change while hashing a large artifact.
            async with db.in_tenant(p.tenant_id) as tx:
                if await _download_scope(tx, p, export_id) != (policy, authz, kind):
                    raise ExportNotFound()
            return DownloadedFile(stream, row["format"])
        except BaseException:
            stream.close()
            raise
    except Exception:
        raise ExportNotFound() from None


async def consume_download(
    db: Database, root: Path, p: Principal, export_id: UUID, token: str
) -> BinaryIO:
    """Compatibility internal handle-only interface."""
    return (await consume_download_file(db, root, p, export_id, token)).stream
