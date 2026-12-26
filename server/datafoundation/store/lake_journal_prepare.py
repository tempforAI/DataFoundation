"""Private journal prepare hooks; no owner SQL, registry or activation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from datafoundation.config import Role

from .key_epoch import EpochKeyring
from .key_epoch_db import load_db_keyring
from .lake_journal_evidence import (
    ClaimedInitialization,
    JournalPhysical,
    LiveInitializationGuard,
    envelope_fingerprint,
)

if TYPE_CHECKING:
    from .lake_prepare import PreparedLakeCatalog


async def bind_journal_claim(self: PreparedLakeCatalog, claim: ClaimedInitialization) -> None:
    """Private opt-in for future offline owner coordinator, before take.

    The claim is an internal observation from the committed owner SQL
    adapter, not an authorization supplied by a request. Existing reserved
    component behavior remains unchanged; no caller presently invokes it.
    """
    from .lake_prepare import LakePreparationError

    if (
        type(claim) is not ClaimedInitialization
        or self._taken
        or self._closed
        or self._invalid
        or self._journal_claim is not None
        or self._snapshot.intent != "initialize"
        or self._endpoint.sslmode != "verify-full"
        or self._settings.role is not Role.WORKER
    ):
        raise LakePreparationError("invalid_request")
    self._journal_claim = claim
    try:
        await self._current()
    except BaseException:
        self._invalid = True
        raise


async def journal_ring(self: PreparedLakeCatalog) -> EpochKeyring:
    from .lake_prepare import LakePreparationError

    claim, snapshot = self._journal_claim, self._snapshot
    if claim is None or (
        claim.tenant_id != snapshot.identity.tenant_id
        or claim.credential_id != snapshot.secret_id
        or claim.credential_version != snapshot.secret_version
        or claim.credential_updated_at != snapshot.secret_updated
        or claim.credential_kek_id != snapshot.envelope.kek_id
        or claim.credential_fingerprint != envelope_fingerprint(snapshot.envelope)
        or claim.tenant_updated_at != snapshot.tenant_updated
        or claim.catalog_updated_at != snapshot.catalog_updated
    ):
        raise LakePreparationError("changed")
    # Existing B/C lane is still KEK1; journal path must additionally
    # authenticate the actual stable active epoch, never legacy fallback.
    try:
        async with self._db.platform() as tx:
            ring = await load_db_keyring(
                tx,
                self._settings.master_key,
                self._settings.master_key_previous,
                for_write=True,
            )
        if (
            not isinstance(ring, EpochKeyring)
            or ring.state.phase != "stable"
            or ring.state.generation != claim.key_epoch_generation
            or ring.state.active != claim.credential_kek_id
            or ring.current_epoch != ring.state.active
        ):
            raise LakePreparationError("credential_invalid")
        return ring
    except LakePreparationError:
        raise
    except Exception:
        raise LakePreparationError("credential_invalid") from None


async def journal_guard_witness(self: PreparedLakeCatalog) -> LiveInitializationGuard:
    """Actual held, verified TLS session identity for mark_started CAS."""
    from .lake_prepare import LakePreparationError

    claim, guard = self._journal_claim, self._guard
    if claim is None or guard is None or guard.sslmode != "verify-full":
        raise LakePreparationError("guard_lost")
    await self.assert_current()
    try:
        physical = JournalPhysical(
            guard.physical.system_identifier,
            guard.physical.database_oid,
            guard.physical.role_oid,
            guard.physical.schema_oid,
        )
        if physical != claim.physical:
            raise LakePreparationError("identity_unverified")
        row = await guard.conn.fetchrow(
            """SELECT pg_catalog.pg_backend_pid() AS pid,backend_start
               FROM pg_catalog.pg_stat_activity
               WHERE pid=pg_catalog.pg_backend_pid()
                 AND application_name='df-lake-reserved-preflight'
                 AND backend_type='client backend'"""
        )
        if row is None:
            raise LakePreparationError("guard_lost")
        result = LiveInitializationGuard(
            claim.tenant_id, physical, row["pid"], row["backend_start"]
        )
        await self.assert_current()
        return result
    except LakePreparationError:
        raise
    except Exception:
        raise LakePreparationError("guard_lost") from None
