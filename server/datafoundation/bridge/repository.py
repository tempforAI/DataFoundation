"""Persistent SSO transactions/sessions and replay claims using existing 0001 tables."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from datafoundation.bridge.sso import LoginState
from datafoundation.store import Database


class LoginRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def save(self, transaction_hash: bytes, value: LoginState) -> None:
        async with self._db.platform() as tx:
            await tx.execute(
                """WITH n AS (SELECT clock_timestamp() AS t)
                   INSERT INTO df.sso_login_states
                         (txn_hash,state,nonce_hash,code_verifier,target_path,created_at,expires_at)
                   SELECT $1,$2,$3,$4,$5,t,LEAST($6,t+interval '10 minutes') FROM n""",
                transaction_hash,
                value.state,
                value.nonce_hash,
                value.verifier,
                value.target,
                value.expires_at,
            )

    async def consume(self, transaction_hash: bytes, state: str) -> LoginState | None:
        async with self._db.platform() as tx:
            row = await tx.fetchrow(
                """DELETE FROM df.sso_login_states
                   WHERE txn_hash=$1 AND state=$2 AND expires_at>clock_timestamp()
                   RETURNING state,nonce_hash,code_verifier,target_path,expires_at""",
                transaction_hash,
                state,
            )
        if row is None:
            return None
        return LoginState(
            str(row["state"]),
            bytes(row["nonce_hash"]),
            str(row["code_verifier"]),
            str(row["target_path"]),
            row["expires_at"],
        )

    async def installation_exists(self, tenant_id: str, installation_id: str) -> bool:
        async with self._db.in_tenant(UUID(tenant_id)) as tx:
            found = await tx.fetchval(
                """SELECT EXISTS (
                     SELECT 1 FROM df.zens_installations AS i
                     JOIN df.tenants AS t ON t.id=i.tenant_id
                     WHERE i.tenant_id=$1 AND i.installation_id=$2
                       AND i.status='active' AND t.status='active'
                       AND EXISTS(SELECT 1 FROM df.zens_link WHERE id=1 AND state='paired')
                       AND i.synced_at>clock_timestamp()-interval '15 minutes'
                   )""",
                UUID(tenant_id),
                UUID(installation_id),
            )
        return found is True

    async def create_session(
        self, *, tenant_id: str, installation_id: str, user_id: str, cookie_hash: bytes
    ) -> bool:
        async with self._db.in_tenant(UUID(tenant_id)) as tx:
            result = await tx.fetchval(
                """WITH n AS (SELECT clock_timestamp() AS t)
                   INSERT INTO df.web_sessions
                         (tenant_id,user_id,token_hash,created_at,last_seen_at,
                          idle_expires_at,absolute_expires_at,member_checked_at)
                   SELECT $1,$3,$4,n.t,n.t,n.t+interval '30 minutes',
                          n.t+interval '8 hours',LEAST(t.org_synced_at,o.synced_at,i.synced_at)
                   FROM df.tenants AS t
                   JOIN df.zens_installations AS i ON i.tenant_id=t.id
                   JOIN df.org_members AS m ON m.tenant_id=t.id
                   JOIN df.org_snapshots AS o ON o.tenant_id=t.id
                   CROSS JOIN n
                   WHERE t.id=$1 AND t.status='active'
                     AND EXISTS(SELECT 1 FROM df.zens_link WHERE id=1 AND state='paired')
                     AND i.installation_id=$2 AND i.status='active'
                     AND m.id=$3 AND m.status='active'
                     AND t.org_synced_at>n.t-interval '15 minutes'
                     AND o.synced_at>n.t-interval '15 minutes'
                     AND i.synced_at>n.t-interval '15 minutes'
                   RETURNING id""",
                UUID(tenant_id),
                UUID(installation_id),
                UUID(user_id),
                cookie_hash,
            )
        return result is not None

    async def claim_replay(self, tenant_id: str, jti: str, purpose: str, expires: int) -> bool:
        if purpose not in {"action", "cancel"}:
            return False
        async with self._db.in_tenant(UUID(tenant_id)) as tx:
            inserted = await tx.fetchval(
                """INSERT INTO df.zens_used_jti(tenant_id,jti,purpose,exp)
                   VALUES($1,$2,$3,$4) ON CONFLICT(tenant_id,jti) DO NOTHING
                   RETURNING jti""",
                UUID(tenant_id),
                UUID(jti),
                purpose,
                datetime.fromtimestamp(expires, UTC),
            )
        return inserted is not None
