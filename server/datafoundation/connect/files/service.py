"""Internal authorized upload and reparse scheduling. HTTP multipart adapter pending."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import AsyncIterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from datafoundation.audit.oplog import Actor, record
from datafoundation.connect.service import SourceService
from datafoundation.jobs.queue import enqueue
from datafoundation.store import Database, Tx
from datafoundation.tenancy.principal import Principal

from .preflight import CSV_MAX, ENCODINGS, MAX_COLUMNS, MAX_ROWS, XLSX_MAX, FileFailure
from .snapshot import Selection


@dataclass(frozen=True)
class UploadOptions:
    encoding: str | None = None
    delimiter: str = "auto"
    skip_rows: int = 0
    header: bool = True
    format_hint: str | None = None
    sheets: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            (self.encoding is not None and self.encoding not in ENCODINGS)
            or self.delimiter not in {"auto", ",", ";", "\t", "|"}
            or type(self.skip_rows) is not int
            or not 0 <= self.skip_rows <= 100
            or type(self.header) is not bool
            or self.format_hint not in (None, "csv", "xlsx")
            or not isinstance(self.sheets, (tuple, list))
            or len(self.sheets) > 20
            or any(not isinstance(s, str) or not s or len(s) > 31 for s in self.sheets)
            or len(set(self.sheets)) != len(self.sheets)
        ):
            raise FileFailure("file_parse_failed", "options")

    def json(self) -> dict[str, Any]:
        return {
            "encoding": self.encoding,
            "delimiter": self.delimiter,
            "skip_rows": self.skip_rows,
            "header": self.header,
            "format_hint": self.format_hint,
            "sheets": list(self.sheets),
        }


def _filename(value: str) -> str:
    cleaned = "".join(c for c in value if ord(c) >= 32 and ord(c) != 127 and c not in "/\\").strip()
    return cleaned[:255] or "upload"


async def _worker_alive(db: Database) -> None:
    async with db.platform() as tx:
        exists = await tx.fetchval(
            "SELECT EXISTS (SELECT 1 FROM df.df_worker_heartbeats "
            "WHERE role='worker' AND beat_at > clock_timestamp() - interval '90 seconds')"
        )
    if not exists:
        raise FileFailure("worker_required")


def _directory(path: Path) -> Path:
    if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
        raise FileFailure("file_parse_failed", "unsafe_directory")
    return path


def _project_truncated_cells(result: dict[str, Any]) -> None:
    sheets = result["sheets"]
    if not isinstance(sheets, list):
        return
    ready_csv = result.get("status") == "ready" and result.get("format") == "csv"
    for sheet in sheets:
        if not isinstance(sheet, dict) or "truncated_cells" not in sheet:
            continue
        rows = sheet.get("rows")
        cols = sheet.get("cols")
        columns = sheet.get("columns")
        count = sheet["truncated_cells"]
        if (
            ready_csv
            and len(sheets) == 1
            and sheet.get("name") == "CSV"
            and sheet.get("hidden") is False
            and sheet.get("selected") is True
            and type(rows) is int
            and 0 <= rows <= 9_007_199_254_740_991
            and type(cols) is int
            and 0 < cols <= 9_007_199_254_740_991
            and isinstance(columns, list)
            and len(columns) == cols
            and all(
                isinstance(column, dict)
                and isinstance(column.get("name"), str)
                and bool(column["name"].strip())
                for column in columns
            )
            and type(count) is int
            and 0 < count <= 9_007_199_254_740_991
            and count <= rows * cols
        ):
            continue
        sheet.pop("truncated_cells", None)


def _project_csv_parse_reason(result: dict[str, Any]) -> None:
    details = result.get("error_details")
    if not isinstance(details, dict):
        return
    marker = details.pop("_df_csv_parse_reason", None)
    details.pop("csv_parse_reason", None)
    job = result.get("job_id")
    if (
        result.get("status") == "failed"
        and result.get("error_code") == "file_parse_failed"
        and result.get("format") in (None, "csv")
        and isinstance(job, UUID)
        and isinstance(marker, dict)
        and set(marker) == {"job_id", "reason"}
        and marker["job_id"] == str(job)
        and marker["reason"] == "inconsistent_columns"
    ):
        details["csv_parse_reason"] = "inconsistent_columns"


def _text_override_name(
    selections: tuple[Selection, ...],
    overrides: dict[str, Any] | None,
    expected_preview_job_id: UUID | None,
) -> str | None:
    if overrides is not None and not isinstance(overrides, dict):
        raise FileFailure("file_parse_failed", "column_overrides")
    if not overrides:
        if expected_preview_job_id is not None:
            raise FileFailure("file_parse_failed", "preview_condition_without_override")
        return None
    if len(selections) != 1 or len(overrides) != 1 or not isinstance(expected_preview_job_id, UUID):
        raise FileFailure("file_parse_failed", "column_overrides")
    name, override = next(iter(overrides.items()))
    if (
        not isinstance(name, str)
        or re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name) is None
        or not isinstance(override, dict)
        or override != {"type": "string"}
    ):
        raise FileFailure("file_parse_failed", "column_overrides")
    return name


def _text_override_descriptor(sheets: Any, requested: str) -> dict[str, Any]:
    if not isinstance(sheets, list) or len(sheets) != 1 or not isinstance(sheets[0], dict):
        raise FileFailure("file_parse_failed", "preview_columns")
    sheet = sheets[0]
    rows, cols, columns = sheet.get("rows"), sheet.get("cols"), sheet.get("columns")
    if (
        sheet.get("name") != "CSV"
        or sheet.get("hidden") is not False
        or sheet.get("selected") is not True
        or type(rows) is not int
        or not 0 <= rows <= MAX_ROWS
        or type(cols) is not int
        or not 1 <= cols <= MAX_COLUMNS
        or not isinstance(columns, list)
        or len(columns) != cols
    ):
        raise FileFailure("file_parse_failed", "preview_columns")
    names: set[str] = set()
    result: dict[str, Any] | None = None
    for ordinal, column in enumerate(columns, 1):
        if not isinstance(column, dict) or set(column) != {"name", "type", "logical_type"}:
            raise FileFailure("file_parse_failed", "preview_columns")
        name, kind, logical = column["name"], column["type"], column["logical_type"]
        if (
            not isinstance(name, str)
            or re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name) is None
            or name in names
            or not isinstance(kind, str)
            or not isinstance(logical, str)
        ):
            raise FileFailure("file_parse_failed", "preview_columns")
        if kind == "decimal":
            dimensions = re.fullmatch(r"decimal\(([1-9][0-9]?),([0-9]{1,2})\)", logical)
            if dimensions is None:
                raise FileFailure("file_parse_failed", "preview_columns")
            precision, scale = (int(value) for value in dimensions.groups())
            if (
                not 1 <= precision <= 38
                or not 0 <= scale <= precision
                or logical != f"decimal({precision},{scale})"
            ):
                raise FileFailure("file_parse_failed", "preview_columns")
        elif (
            kind not in {"integer", "float", "boolean", "date", "timestamp", "string"}
            or logical != kind
        ):
            raise FileFailure("file_parse_failed", "preview_columns")
        names.add(name)
        if name == requested:
            result = {"ordinal": ordinal, "name": name, "logical_type": logical}
    if result is None:
        raise FileFailure("file_parse_failed", "preview_columns")
    return result


class FileService:
    def __init__(self, db: Database, sources: SourceService, data_dir: Path, *, tier: int) -> None:
        self.db, self.sources, self.data_dir, self.tier = db, sources, data_dir, tier

    async def _source(self, tx: Tx, principal: Principal, source: UUID) -> None:
        await self.sources._permission(tx, principal, source, manage=True)
        state = await tx.fetchrow(
            "SELECT type,lifecycle FROM df.sources WHERE id=$1 FOR UPDATE", source
        )
        if (
            state is None
            or state["type"] != "file"
            or state["lifecycle"] not in ("draft", "enabled")
        ):
            raise FileFailure("source_state_invalid")

    async def prepare_upload(self, principal: Principal, source: UUID) -> None:
        if self.tier != 1:
            raise FileFailure("file_parse_failed", "tier_not_implemented")
        await _worker_alive(self.db)
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._source(tx, principal, source)

    async def view(self, principal: Principal, version: UUID) -> dict[str, Any]:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            row = await tx.fetchrow(
                """SELECT id,source_id,file_name,size_bytes,sha256,format,encoding,
                    encoding_confidence,options::text,sheets::text,status,error_code,
                    error_details::text,job_id,original_deleted_at,created_at,parsed_at
                    FROM df.file_versions WHERE id=$1""",
                version,
            )
            if row is None:
                raise FileFailure("file_version_not_found")
            await self.sources._permission(tx, principal, row["source_id"], manage=False)
            result = dict(row)
            for key in ("options", "sheets", "error_details"):
                if result[key] is not None:
                    result[key] = json.loads(result[key])
            _project_truncated_cells(result)
            _project_csv_parse_reason(result)
            return result

    async def upload(
        self,
        principal: Principal,
        source: UUID,
        filename: str,
        chunks: AsyncIterable[bytes],
        options: UploadOptions = UploadOptions(),
    ) -> UUID:
        if self.tier != 1:
            raise FileFailure("file_parse_failed", "tier_not_implemented")
        await _worker_alive(self.db)
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._source(tx, principal, source)
        incoming = _directory(self.data_dir / "incoming")
        tenant_dir = incoming / str(principal.tenant_id)
        tenant_dir.mkdir(mode=0o700, exist_ok=True)
        _directory(tenant_dir)
        version = uuid4()
        path = tenant_dir / f"{version}.upload"
        size, digest = 0, hashlib.sha256()
        first = bytearray()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        complete = False
        try:
            with os.fdopen(fd, "wb") as stream:
                async with asyncio.timeout(120):
                    async for chunk in chunks:
                        if not isinstance(chunk, bytes):
                            raise FileFailure("file_parse_failed", "upload_chunk")
                        size += len(chunk)
                        if len(first) < 4:
                            first.extend(chunk[: 4 - len(first)])
                        cap = XLSX_MAX if first == b"PK\x03\x04" else CSV_MAX
                        if size > cap:
                            raise FileFailure("file_too_large")
                        digest.update(chunk)
                        stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            if not size:
                raise FileFailure("file_parse_failed", "empty_upload")
            await _worker_alive(self.db)
            # Recheck active session, ACL, worker and quota immediately before
            # metadata commit; no untrusted filename becomes a path.
            async with self.db.in_tenant(principal.tenant_id) as tx:
                await self._source(tx, principal, source)
                quota = await tx.fetchrow(
                    "SELECT file_quota_bytes,file_bytes_used FROM df.tenants "
                    "WHERE id=$1 FOR UPDATE",
                    principal.tenant_id,
                )
                if quota is None or (
                    quota["file_quota_bytes"] is not None
                    and quota["file_bytes_used"] + size > quota["file_quota_bytes"]
                ):
                    raise FileFailure("lake_quota_exceeded", "tenant_quota")
                job = await enqueue(
                    tx,
                    tenant_id=principal.tenant_id,
                    kind="file_ingest",
                    target_id=version,
                    idempotency_key=f"file_ingest:{version}:parse:1",
                    payload={"phase": "parse"},
                    requested_by=principal.user_id,
                )
                if job is None:
                    raise FileFailure("file_parse_failed", "queue_conflict")
                await tx.execute(
                    """INSERT INTO df.file_versions(id,tenant_id,source_id,file_name,size_bytes,
                        sha256,options,original_path,uploaded_by,job_id)
                        VALUES($1,$2,$3,$4,$5,$6,$7::jsonb,$8,$9,$10)""",
                    version,
                    principal.tenant_id,
                    source,
                    _filename(filename),
                    size,
                    digest.hexdigest(),
                    json.dumps(options.json()),
                    str(path.relative_to(self.data_dir)),
                    principal.user_id,
                    job,
                )
                await tx.execute(
                    """UPDATE df.tenants SET file_bytes_used=file_bytes_used+$2,
                        usage_updated_at=clock_timestamp() WHERE id=$1""",
                    principal.tenant_id,
                    size,
                )
                await record(
                    tx,
                    tenant_id=principal.tenant_id,
                    action="source.file.upload",
                    actor=Actor("member", str(principal.user_id), principal.name),
                    target_type="source",
                    target_id=str(source),
                    detail={"file_version_id": str(version), "size_bytes": size},
                )
                # Once commit is attempted, do not delete on ambiguous DB result.
                complete = True
        finally:
            if not complete:
                path.unlink(missing_ok=True)
        return version

    async def reparse(self, principal: Principal, version: UUID, options: UploadOptions) -> UUID:
        if self.tier != 1:
            raise FileFailure("file_parse_failed", "tier_not_implemented")
        await _worker_alive(self.db)
        async with self.db.in_tenant(principal.tenant_id) as tx:
            existing = await tx.fetchrow(
                "SELECT source_id,status,original_deleted_at FROM df.file_versions WHERE id=$1",
                version,
            )
            if existing is None:
                raise FileFailure("file_version_not_found")
            await self._source(tx, principal, existing["source_id"])
            locked = await tx.fetchrow(
                """SELECT f.status,f.original_deleted_at,j.status AS job_status
                FROM df.file_versions f LEFT JOIN df.df_jobs j ON j.id=f.job_id
                WHERE f.id=$1 FOR UPDATE OF f""",
                version,
            )
            if (
                locked is None
                or locked["status"] not in ("ready", "failed")
                or locked["job_status"] not in ("done", "failed", "canceled")
                or locked["original_deleted_at"] is not None
            ):
                raise FileFailure("file_version_not_ready")
            job = await enqueue(
                tx,
                tenant_id=principal.tenant_id,
                kind="file_ingest",
                target_id=version,
                idempotency_key=f"file_ingest:{version}:parse:{uuid4()}",
                payload={"phase": "parse"},
                requested_by=principal.user_id,
            )
            if job is None:
                raise FileFailure("file_parse_failed", "queue_conflict")
            await tx.execute(
                """UPDATE df.file_versions SET options=$2::jsonb,status='uploaded',job_id=$3,
                    error_code='',error_details=NULL WHERE id=$1""",
                version,
                json.dumps(options.json()),
                job,
            )
            return job

    async def land(
        self,
        principal: Principal,
        version: UUID,
        selections: tuple[Selection, ...],
        *,
        write_mode: str = "replace",
        column_overrides: dict[str, Any] | None = None,
        expected_preview_job_id: UUID | None = None,
    ) -> UUID:
        text_column_name = None
        if column_overrides is not None or expected_preview_job_id is not None:
            text_column_name = _text_override_name(
                selections, column_overrides, expected_preview_job_id
            )
        if self.tier != 1 or write_mode != "replace":
            raise FileFailure("file_parse_failed", "write_mode_not_implemented")
        names = [s.name for s in selections]
        if (
            not 1 <= len(names) <= 20
            or len(set(names)) != len(names)
            or any(
                not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", n) or n.startswith("df_") for n in names
            )
        ):
            raise FileFailure("file_parse_failed", "dataset_name")
        await _worker_alive(self.db)
        async with self.db.in_tenant(principal.tenant_id) as tx:
            row = await tx.fetchrow("SELECT source_id FROM df.file_versions WHERE id=$1", version)
            if row is None:
                raise FileFailure("file_version_not_found")
            await self._source(tx, principal, row["source_id"])
            if text_column_name is None:
                current = await tx.fetchrow(
                    """SELECT f.status,f.format,f.sheets::text,f.original_deleted_at,
                    j.status AS job_status
                    FROM df.file_versions f LEFT JOIN df.df_jobs j ON j.id=f.job_id
                    WHERE f.id=$1 FOR UPDATE OF f""",
                    version,
                )
            else:
                current = await tx.fetchrow(
                    """SELECT f.status,f.format,f.sheets::text,f.original_deleted_at,
                        j.status AS job_status,f.job_id,
                        (j.tenant_id=f.tenant_id AND j.kind='file_ingest'
                         AND j.target_id=f.id AND j.payload->>'phase'='parse') AS preview_job
                        FROM df.file_versions f LEFT JOIN df.df_jobs j ON j.id=f.job_id
                        WHERE f.id=$1 FOR UPDATE OF f""",
                    version,
                )
                if current is not None:
                    if (
                        current["job_id"] != expected_preview_job_id
                        or current["preview_job"] is False
                    ):
                        raise FileFailure("file_version_not_ready", "preview_changed")
                    if current["preview_job"] is not True:
                        raise FileFailure("file_version_not_ready")
            if (
                current is None
                or current["status"] != "ready"
                or current["job_status"] != "done"
                or current["original_deleted_at"] is not None
            ):
                raise FileFailure("file_version_not_ready")
            text_override = None
            if text_column_name is None:
                sheets = json.loads(current["sheets"])
            else:
                if current["format"] != "csv":
                    raise FileFailure("file_parse_failed", "column_overrides")
                try:
                    sheets = json.loads(current["sheets"])
                except (TypeError, ValueError):
                    raise FileFailure("file_parse_failed", "preview_columns") from None
                text_override = _text_override_descriptor(sheets, text_column_name)
            if current["format"] == "csv":
                if len(selections) != 1 or selections[0].sheet not in (None, "CSV"):
                    raise FileFailure("file_parse_failed", "csv_selection")
            elif any(s.sheet not in {entry["name"] for entry in sheets} for s in selections):
                raise FileFailure("file_parse_failed", "xlsx_selection")
            if await tx.fetchval(
                "SELECT EXISTS(SELECT 1 FROM df.datasets WHERE space='raw' "
                "AND name=ANY($1::text[]))",
                names,
            ):
                raise FileFailure("dataset_name_taken")
            if text_override is None:
                job = await enqueue(
                    tx,
                    tenant_id=principal.tenant_id,
                    kind="file_ingest",
                    target_id=version,
                    idempotency_key=f"file_ingest:{version}:land:{uuid4()}",
                    payload={
                        "phase": "land",
                        "actor_id": str(principal.user_id),
                        "selections": [
                            {
                                "name": sel.name,
                                "sheet": None if current["format"] == "csv" else sel.sheet,
                            }
                            for sel in selections
                        ],
                    },
                    requested_by=principal.user_id,
                )
            else:
                job = await enqueue(
                    tx,
                    tenant_id=principal.tenant_id,
                    kind="file_ingest",
                    target_id=version,
                    idempotency_key=f"file_ingest:{version}:land:{uuid4()}",
                    payload={
                        "phase": "land",
                        "actor_id": str(principal.user_id),
                        "selections": [
                            {
                                "name": selections[0].name,
                                "sheet": None,
                                "text_override": text_override,
                            }
                        ],
                    },
                    requested_by=principal.user_id,
                )
            if job is None:
                raise FileFailure("file_parse_failed", "queue_conflict")
            await tx.execute("UPDATE df.file_versions SET job_id=$2 WHERE id=$1", version, job)
            await record(
                tx,
                tenant_id=principal.tenant_id,
                action="source.file.land",
                actor=Actor("member", str(principal.user_id), principal.name),
                target_type="source",
                target_id=str(row["source_id"]),
                detail={"file_version_id": str(version), "sheet_count": len(selections)},
            )
            return job
