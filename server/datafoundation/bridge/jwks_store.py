"""Persistent public JWKS replica, scoped to the current pairing and bounded by TTL."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from uuid import UUID

from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.tokens import JWKSCache, Unauthorized
from datafoundation.store import Database, Tx

_KID = re.compile(r"zk_[0-9]{8}_[0-9a-f]{8}")


class PersistentJWKS:
    def __init__(
        self, db: Database, client: ZensClient, client_id: UUID, paired_at: datetime
    ) -> None:
        self.db, self.client, self.client_id, self.paired_at = db, client, client_id, paired_at

    async def _current(self, tx: Tx) -> None:
        active = await tx.fetchval(
            """SELECT EXISTS(SELECT 1 FROM df.zens_link WHERE id=1 AND state='paired'
                  AND client_id=$1 AND paired_at=$2)""",
            self.client_id,
            self.paired_at,
        )
        if active is not True:
            raise Unauthorized()

    @staticmethod
    def _validate(document: dict[str, Any]) -> list[dict[str, Any]]:
        JWKSCache._parse(document)
        values = document.get("keys")
        if not isinstance(values, list):
            raise Unauthorized()
        keys: list[dict[str, Any]] = []
        for value in values:
            if not isinstance(value, dict) or not _KID.fullmatch(value["kid"]):
                raise Unauthorized()
            keys.append(value)
        return keys

    async def fetch(self) -> dict[str, Any]:
        # Pairing and refresh serialize across processes. The lock is released on error.
        async with self.db.platform() as tx:
            await tx.execute("SELECT pg_advisory_xact_lock(df.advisory_key('df_pairing'))")
            await self._current(tx)
            doc = await self.client.jwks()
            keys = self._validate(doc)
            await tx.execute(
                """UPDATE df.zens_jwks_keys
                   SET absent_since=COALESCE(absent_since,clock_timestamp())
                   WHERE NOT(kid=ANY($1::text[]))""",
                [x["kid"] for x in keys],
            )
            await tx.executemany(
                """INSERT INTO df.zens_jwks_keys(kid,kty,crv,alg,x)
                   VALUES($1,'OKP','Ed25519','EdDSA',$2)
                   ON CONFLICT(kid) DO UPDATE SET x=EXCLUDED.x,
                     fetched_at=clock_timestamp(),absent_since=NULL""",
                [(x["kid"], x["x"]) for x in keys],
            )
            await tx.execute(
                "DELETE FROM df.zens_jwks_keys WHERE absent_since < "
                "clock_timestamp()-interval '24 hours'"
            )
        return doc

    async def preload(self, cache: JWKSCache) -> None:
        async with self.db.platform() as tx:
            await tx.execute("SELECT pg_advisory_xact_lock(df.advisory_key('df_pairing'))")
            await self._current(tx)
            rows = await tx.fetch(
                """SELECT kid,kty,crv,alg,x,
                     EXTRACT(EPOCH FROM fetched_at+interval '1 hour'-clock_timestamp()) AS remaining
                   FROM df.zens_jwks_keys WHERE absent_since IS NULL"""
            )
        if not rows:
            return
        ttl = min(float(row["remaining"]) for row in rows)
        if ttl <= 0:
            return
        doc = {
            "keys": [
                {
                    "kid": row["kid"],
                    "kty": row["kty"],
                    "crv": row["crv"],
                    "alg": row["alg"],
                    "x": row["x"],
                    "use": "sig",
                }
                for row in rows
            ]
        }
        self._validate(doc)
        cache.prime(doc, min(3600, ttl))
