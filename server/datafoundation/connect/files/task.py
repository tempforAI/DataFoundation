"""Worker-only file_ingest preview; job association and active lease checked."""

from __future__ import annotations

import json
import os
import shutil
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import duckdb

from datafoundation.engine.factory import SnapshotSpec
from datafoundation.engine.worker import await_owned_thread, worker_snapshot
from datafoundation.jobs.errors import JobFailed, JobNotNeeded, LeaseLost
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.policy.decision import PolicyError, decide_resource
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Tx

from .preflight import FileFailure, _csv_rows_with_truncation, inspect
from .service import UploadOptions
from .snapshot import (
    Selection,
    TextColumn,
    _copy_upload,
    _excel_rows,
    _open_upload,
    _prepare_columns,
    _prepare_counted_columns,
    _safe_child,
    land_confirmed,
)


class _CsvParseFailure(FileFailure):
    """Known width failure after this attempt identified a CSV."""


def _selection(item: dict[str, Any]) -> Selection:
    if "text_override" not in item:
        return Selection(**item)
    descriptor = item["text_override"]
    if (
        set(item) != {"name", "sheet", "text_override"}
        or not isinstance(descriptor, dict)
        or set(descriptor) != {"ordinal", "name", "logical_type"}
    ):
        raise FileFailure("file_parse_failed", "text_override")
    return Selection(item["name"], item["sheet"], TextColumn(**descriptor))


def _preview(
    root: Path,
    extensions: Path,
    tenant: UUID,
    version: UUID,
    job: UUID,
    size: int,
    digest: str,
    options: UploadOptions,
) -> tuple[str, str, float | None, list[dict[str, Any]]]:
    _safe_child(root / "files", str(tenant))
    _safe_child(root / "tmp" / "worker", str(tenant))
    # Only the Excel task requires the verified extension. Upload always lives
    # outside DuckDB allowlists until a verified copy enters owned spill.
    original = root / "incoming" / str(tenant) / f"{version}.upload"
    try:
        fd = _open_upload(original)
    except OSError:
        raise FileFailure("file_parse_failed", "upload_unavailable") from None
    with os.fdopen(fd, "rb") as stream:
        magic = stream.read(4)
    spec = SnapshotSpec(
        root,
        extensions,
        tenant,
        role="worker",
        job_id=job,
        preload=("excel",) if magic == b"PK\x03\x04" else (),
    )
    with worker_snapshot(spec) as con:
        spill = root / "tmp" / "worker" / str(tenant) / str(job)
        raw = spill / "upload.xlsx"
        _copy_upload(original, raw, size, digest)
        info = inspect(raw, encoding=options.encoding)
        if options.format_hint is not None and options.format_hint != info.format:
            raise FileFailure("file_type_unsupported", "format_mismatch")
        if options.sheets and (
            info.format != "xlsx" or set(options.sheets) - {s.name for s in info.sheets}
        ):
            raise FileFailure("file_parse_failed", "worksheet_selection")
        sheets: list[dict[str, Any]] = []
        if info.format == "csv":
            try:
                columns, count, truncated_cells = _prepare_counted_columns(
                    lambda: _csv_rows_with_truncation(raw, info, delimiter=options.delimiter),
                    skip_rows=options.skip_rows,
                    header=options.header,
                )
            except FileFailure as exc:
                if exc.code == "file_parse_failed" and exc.limit == "inconsistent_columns":
                    raise _CsvParseFailure(exc.code, exc.limit) from None
                raise
            sheets.append(
                {
                    "name": "CSV",
                    "hidden": False,
                    "selected": True,
                    "rows": count,
                    "cols": len(columns),
                    "columns": [
                        {
                            "name": column.name,
                            "type": column.kind,
                            "logical_type": column.logical_type,
                        }
                        for column in columns
                    ],
                }
            )
            if truncated_cells > 0:
                sheets[-1]["truncated_cells"] = truncated_cells
        else:
            # All sheet metadata is listed, but at most the first twenty
            # visible sheets are selected/parsed by default.
            selected = 0
            for sheet in info.sheets:
                select = (
                    sheet.name in options.sheets
                    if options.sheets
                    else not sheet.hidden and selected < 20
                )
                item: dict[str, Any] = {
                    "name": sheet.name,
                    "hidden": sheet.hidden,
                    "selected": select,
                }
                if select:
                    selected += 1
                    columns, count = _prepare_columns(
                        partial(_excel_rows, con, raw, sheet.name),
                        skip_rows=options.skip_rows,
                        header=options.header,
                    )
                    item.update(
                        rows=count,
                        cols=len(columns),
                        columns=[
                            {
                                "name": column.name,
                                "type": column.kind,
                                "logical_type": column.logical_type,
                            }
                            for column in columns
                        ],
                    )
                sheets.append(item)
        return info.format, info.encoding or "", info.confidence, sheets


async def _mine(tx: Tx, ctx: JobContext) -> None:
    ctx.ensure_lease()
    same = await tx.fetchval(
        """SELECT id FROM df.df_jobs
            WHERE id=$1 AND locked_by=$2 AND attempts=$3 AND status='running'
            AND locked_until>=clock_timestamp() FOR UPDATE""",
        ctx.job.id,
        ctx.job.locked_by,
        ctx.job.attempts,
    )
    if not same:
        raise LeaseLost(str(ctx.job.id))


def register(registry: Registry, root: Path, extensions: Path) -> None:
    async def parse(ctx: JobContext) -> dict[str, Any]:
        if ctx.job.payload.get("phase") == "land":
            return await _land(ctx, root, extensions)
        version = ctx.job.target_id
        if version is None or ctx.job.payload.get("phase") != "parse":
            raise JobFailed("file_parse_failed")
        async with ctx.tenant() as tx:
            await _mine(tx, ctx)
            row = await tx.fetchrow(
                """SELECT f.id, f.source_id, f.status, f.options::text,f.size_bytes,f.sha256,
                    f.original_deleted_at,s.lifecycle,s.type FROM df.file_versions f
                    JOIN df.sources s ON s.id=f.source_id AND s.tenant_id=f.tenant_id
                    WHERE f.id=$1 AND f.job_id=$2 FOR UPDATE OF f""",
                version,
                ctx.job.id,
            )
            if (
                row is None
                or row["original_deleted_at"] is not None
                or row["lifecycle"] not in ("draft", "enabled")
                or row["type"] != "file"
            ):
                raise JobNotNeeded("file_version_not_ready")
            if row["status"] not in ("uploaded", "parsing"):
                raise JobNotNeeded("file_version_not_ready")
            await tx.execute("UPDATE df.file_versions SET status='parsing' WHERE id=$1", version)
        try:
            options = UploadOptions(**json.loads(row["options"]))
            # A unique spill UUID per attempt avoids collision with a stale
            # attempt. The DB job identity remains unchanged.

            format, encoding, confidence, sheets = await await_owned_thread(
                _preview,
                root,
                extensions,
                ctx.job.tenant_id,
                version,
                uuid4(),
                row["size_bytes"],
                row["sha256"],
                options,
            )
        except (FileFailure, ValueError, TypeError, duckdb.Error) as exc:
            code = exc.code if isinstance(exc, FileFailure) else "file_parse_failed"
            details = None
            if (
                isinstance(exc, _CsvParseFailure)
                and exc.code == "file_parse_failed"
                and exc.limit == "inconsistent_columns"
            ):
                details = json.dumps(
                    {
                        "_df_csv_parse_reason": {
                            "job_id": str(ctx.job.id),
                            "reason": "inconsistent_columns",
                        }
                    }
                )
            async with ctx.tenant() as tx:
                await _mine(tx, ctx)
                await tx.execute(
                    """UPDATE df.file_versions SET status='failed',error_code=$3,
                        error_details=CASE
                            WHEN jsonb_typeof(error_details)='object' THEN
                                CASE WHEN $4::jsonb IS NULL
                                    THEN error_details - '_df_csv_parse_reason'
                                    ELSE error_details || $4::jsonb END
                            WHEN error_details IS NULL OR jsonb_typeof(error_details)='null'
                                THEN COALESCE($4::jsonb,error_details)
                            ELSE error_details END,
                        parsed_at=clock_timestamp() WHERE id=$1 AND job_id=$2""",
                    version,
                    ctx.job.id,
                    code,
                    details,
                )
            raise JobFailed(code) from None
        async with ctx.tenant() as tx:
            await _mine(tx, ctx)
            current = await tx.fetchval(
                """UPDATE df.file_versions SET status='ready',format=$3,encoding=$4,
                    sheets=$5::jsonb,encoding_confidence=$6,error_code='',
                    error_details=CASE WHEN jsonb_typeof(error_details)='object'
                        THEN error_details - '_df_csv_parse_reason' ELSE error_details END,
                    parsed_at=clock_timestamp()
                    WHERE id=$1 AND job_id=$2 AND status='parsing' RETURNING id""",
                version,
                ctx.job.id,
                format,
                encoding,
                json.dumps(sheets, ensure_ascii=False),
                confidence,
            )
            if current is None:
                raise JobNotNeeded("file_version_not_ready")
            await tx.execute(
                """UPDATE df.sources SET connectivity_status='ok',connectivity_category='ok',
                    connectivity_config_version=config_version,discovery_status='succeeded',
                    discovered_at=clock_timestamp(),updated_at=clock_timestamp()
                    WHERE id=$1 AND type='file' AND lifecycle IN ('draft','enabled')""",
                row["source_id"],
            )
        return {
            "sheet_count": len(sheets),
            "selected_count": sum(bool(s["selected"]) for s in sheets),
        }

    registry.register("file_ingest", parse, timeout=timedelta(minutes=30))


async def _allowed(tx: Tx, ctx: JobContext, actor: UUID, source: UUID) -> None:
    feature = await tx.fetchval(
        """SELECT EXISTS(SELECT 1 FROM df.org_members m WHERE m.id=$1 AND m.status='active'
        AND (m.identity='owner' OR EXISTS(
           SELECT 1 FROM df.feature_grants f WHERE 'df.source.manage'=ANY(f.features)
           AND (f.role_key=m.identity OR f.role_key IN
              (SELECT role_key FROM df.org_member_roles WHERE user_id=m.id)))))""",
        actor,
    )
    try:
        snap = await load_snapshot_tx(tx, ctx.job.tenant_id, actor, "web")
        now = await tx.fetchval("SELECT clock_timestamp()")
        if not feature or not decide_resource(
            snap.principal, "source", str(source), "manage", snap.grants, now
        ):
            raise JobNotNeeded("permission_denied")
    except PolicyError:
        raise JobNotNeeded("permission_denied") from None


async def _land(ctx: JobContext, root: Path, extensions: Path) -> dict[str, Any]:
    version = ctx.job.target_id
    if version is None:
        raise JobFailed("file_version_not_ready")
    try:
        actor = UUID(str(ctx.job.payload["actor_id"]))
        selections = tuple(_selection(item) for item in ctx.job.payload["selections"])
    except (FileFailure, KeyError, TypeError, ValueError):
        raise JobFailed("file_parse_failed") from None
    async with ctx.tenant() as tx:
        row = await tx.fetchrow(
            """SELECT f.source_id,f.status,f.format,f.options::text,f.size_bytes,f.sha256,
                f.original_deleted_at,s.lifecycle,s.type FROM df.file_versions f
                JOIN df.sources s ON s.id=f.source_id AND s.tenant_id=f.tenant_id
                WHERE f.id=$1 AND f.job_id=$2""",
            version,
            ctx.job.id,
        )
        if (
            row is None
            or row["status"] != "ready"
            or row["original_deleted_at"] is not None
            or row["lifecycle"] not in ("draft", "enabled")
            or row["type"] != "file"
        ):
            raise JobNotNeeded("file_version_not_ready")
        await _allowed(tx, ctx, actor, row["source_id"])
        await _mine(tx, ctx)
        initial_quota = await tx.fetchrow(
            "SELECT file_quota_bytes,file_bytes_used FROM df.tenants WHERE id=$1",
            ctx.job.tenant_id,
        )
        if initial_quota is None:
            raise JobNotNeeded("file_version_not_ready")
        limit = 1024 * 1024 * 1024
        if initial_quota["file_quota_bytes"] is not None:
            limit = min(limit, initial_quota["file_quota_bytes"] - initial_quota["file_bytes_used"])
        if limit < 1:
            raise JobFailed("lake_quota_exceeded")
        if await tx.fetchval(
            "SELECT EXISTS(SELECT 1 FROM df.datasets WHERE space='raw' AND name=ANY($1::text[]))",
            [sel.name for sel in selections],
        ):
            raise JobFailed("dataset_name_taken")
    try:
        options = UploadOptions(**json.loads(row["options"]))
        if any(sel.text_override is not None for sel in selections) and (
            row["format"] != "csv" or options.format_hint not in (None, "csv") or options.sheets
        ):
            raise FileFailure("file_parse_failed", "text_override")
        spec = SnapshotSpec(
            root,
            extensions,
            ctx.job.tenant_id,
            role="worker",
            job_id=uuid4(),
            preload=("excel",) if row["format"] == "xlsx" else (),
        )
        outputs = await await_owned_thread(
            land_confirmed,
            spec,
            row["source_id"],
            version,
            size=row["size_bytes"],
            sha256=row["sha256"],
            selections=selections,
            encoding=options.encoding,
            delimiter=options.delimiter,
            skip_rows=options.skip_rows,
            header=options.header,
            max_output_bytes=limit,
        )
    except (FileFailure, ValueError, TypeError) as exc:
        raise JobFailed(exc.code if isinstance(exc, FileFailure) else "file_parse_failed") from None
    size = sum((root / item.path).stat().st_size for item in outputs)
    # The native snapshot is immutable and not exposed by a logical dataset
    # until the following transaction commits. On a failed/ambiguous commit,
    # retain the unregistered version for explicit orphan recovery, never
    # delete a file which might already have a committed reference.
    published_dir = root / "files" / str(ctx.job.tenant_id) / str(row["source_id"]) / str(version)
    identity = published_dir.stat()
    try:
        async with ctx.tenant() as tx:
            quota = await tx.fetchrow(
                "SELECT file_quota_bytes,file_bytes_used FROM df.tenants WHERE id=$1 FOR UPDATE",
                ctx.job.tenant_id,
            )
            await _allowed(tx, ctx, actor, row["source_id"])
            await _mine(tx, ctx)
            current = await tx.fetchrow(
                """SELECT f.id FROM df.file_versions f JOIN df.sources s
                    ON s.id=f.source_id AND s.tenant_id=f.tenant_id
                    WHERE f.id=$1 AND f.job_id=$2 AND f.source_id=$3 AND f.status='ready'
                    AND s.type='file' AND s.lifecycle IN ('draft','enabled') FOR UPDATE OF f""",
                version,
                ctx.job.id,
                row["source_id"],
            )
            if current is None:
                raise JobNotNeeded("file_version_not_ready")
            if quota is None or (
                quota["file_quota_bytes"] is not None
                and quota["file_bytes_used"] + size > quota["file_quota_bytes"]
            ):
                raise JobFailed("lake_quota_exceeded")
            for item in outputs:
                dataset = await tx.fetchval(
                    """INSERT INTO df.datasets(tenant_id,space,name,kind,storage,origin,physical,
                        owner_id,row_estimate,created_by,last_loaded_at)
                        VALUES($1,'raw',$2,'lake','file_snapshot','upload',$3::jsonb,$4,$5,$4,clock_timestamp())
                        ON CONFLICT(tenant_id,space,name) DO NOTHING RETURNING id""",
                    ctx.job.tenant_id,
                    item.name,
                    json.dumps({"file_version_id": str(version), "path": item.path}),
                    actor,
                    item.rows,
                )
                if not isinstance(dataset, UUID):
                    raise JobFailed("dataset_name_taken")
                for ordinal, column in enumerate(item.column_specs, 1):
                    await tx.execute(
                        """INSERT INTO df.dataset_columns(tenant_id,dataset_id,ordinal,name,
                            logical_type,engine_type,sensitivity_pending,label)
                            VALUES($1,$2,$3,$4,$5,$6,true,$7)""",
                        ctx.job.tenant_id,
                        dataset,
                        ordinal,
                        column.name,
                        column.logical_type,
                        column.engine_type,
                        column.label,
                    )
                # New committed dataset only: provenance uses the already
                # authorized, locked current file-version/source binding.
                await tx.execute(
                    """INSERT INTO df.lineage_edges(tenant_id,from_type,from_id,to_type,to_id,
                       via_type,via_id) VALUES($1,'source',$2,'dataset',$3,'upload',$4)""",
                    ctx.job.tenant_id,
                    str(row["source_id"]),
                    str(dataset),
                    str(version),
                )
            await tx.execute(
                """UPDATE df.tenants SET file_bytes_used=file_bytes_used+$2,
                   usage_updated_at=clock_timestamp(),policy_version=policy_version+1
                   WHERE id=$1""",
                ctx.job.tenant_id,
                size,
            )
    except (JobFailed, JobNotNeeded, LeaseLost):
        # These are deliberate business failures, not uncertain DB transport/
        # commit errors. The transaction rolled back. Remove only the exact
        # newly written inode if no committed logical dataset references it.
        async with ctx.tenant() as tx:
            referenced = await tx.fetchval(
                "SELECT EXISTS(SELECT 1 FROM df.datasets WHERE physical->>'file_version_id'=$1)",
                str(version),
            )
        if not referenced and not published_dir.is_symlink() and published_dir.is_dir():
            current_identity = published_dir.stat()
            expected = {Path(item.path).name for item in outputs}
            if (
                (current_identity.st_dev, current_identity.st_ino)
                == (identity.st_dev, identity.st_ino)
                and {p.name for p in published_dir.iterdir()} == expected
                and shutil.rmtree.avoids_symlink_attacks
            ):
                shutil.rmtree(published_dir)
        raise
    return {"dataset_count": len(outputs), "row_count": sum(item.rows for item in outputs)}
