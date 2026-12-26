"""Append-only access audit. The caller must not return data before commit."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from datafoundation.logs import redact_text
from datafoundation.store import Tx


@dataclass(frozen=True)
class AccessRecord:
    tenant_id: UUID
    principal_id: UUID
    principal_name: str
    request_id: UUID
    query_id: UUID
    occurred_at: datetime
    duration_ms: int
    sql: str = field(repr=False)
    channel: str = "sql"
    origin: str = "console"
    status: str = "error"
    error_code: str = ""
    rewritten_hash: str = ""
    datasets: tuple[dict[str, str], ...] = ()
    columns: tuple[dict[str, str], ...] = ()
    grants: tuple[str, ...] = ()
    row_filters: tuple[dict[str, str], ...] = ()
    result_refs: tuple[str, ...] = ()
    rows: int = 0
    bytes: int = 0
    truncated_by: str | None = None
    authz_version: int | None = None
    policy_version: int | None = None
    turn_id: UUID | None = None
    purpose: str = "query"
    export_id: UUID | None = None
    agent_tool: str = ""
    zens_request_id: str = ""
    agent_key: str = ""
    agent_version: int | None = None
    agent_trial: bool | None = None


_SQL_SECRET = re.compile(
    r"(?i)\b(password|passwd|secret|token|key_id|client_secret)\s*(?:=\s*)?'(?:''|[^'])*'"
)


def audit_sql(sql: str) -> str:
    value = redact_text(sql.replace("\x00", ""))
    return _SQL_SECRET.sub(lambda match: match.group(1) + " '***'", value)[:100_000]


def sql_hash(sql: str) -> str:
    return hashlib.sha256(sql.encode("utf-8", "replace")).hexdigest()


async def append_access(tx: Tx, record: AccessRecord) -> None:
    # Original SQL is permitted access-audit data, not revised SQL, policy
    # literals, source credentials or result rows. NUL cannot be stored in PG.
    original = audit_sql(record.sql)
    await tx.execute(
        """INSERT INTO df.access_log
        (tenant_id,principal_kind,principal_id,principal_name,request_id,query_id,occurred_at,
         duration_ms,sql_text,sql_hash,rewritten_hash,channel,origin,status,error_code,
         datasets,columns,grants,row_filters,result_refs,rows_returned,bytes_returned,truncated,
         truncated_by,authz_version,policy_version,agent_turn_id,purpose,export_id,
         agent_tool,zens_request_id,agent_key,agent_version,agent_trial)
        VALUES($1,'member',$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,
         $15::jsonb,$16::jsonb,$17::jsonb,$18::jsonb,$19::jsonb,$20,$21,$22,$23,$24,$25,$26,$27,$28,$29,$30,$31,$32,$33)""",
        record.tenant_id,
        str(record.principal_id),
        record.principal_name,
        record.request_id,
        record.query_id,
        record.occurred_at,
        record.duration_ms,
        original,
        sql_hash(record.sql),
        record.rewritten_hash,
        record.channel,
        record.origin,
        record.status,
        record.error_code,
        json.dumps(record.datasets),
        json.dumps(record.columns),
        json.dumps(record.grants),
        json.dumps(record.row_filters),
        json.dumps(record.result_refs),
        record.rows,
        record.bytes,
        record.truncated_by is not None,
        record.truncated_by,
        record.authz_version,
        record.policy_version,
        record.turn_id,
        record.purpose,
        record.export_id,
        record.agent_tool,
        record.zens_request_id,
        record.agent_key,
        record.agent_version,
        record.agent_trial,
    )
