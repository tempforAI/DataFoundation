"""Tenant/source/version-bound database credential sealing (06 §9.1)."""

from __future__ import annotations

import json
from uuid import UUID

from datafoundation.config import Secret
from datafoundation.store.sealing import DecryptError, Sealed, seal, unseal

from .source import database_password


def credential_aad(tenant_id: UUID, source_id: UUID, version: int) -> bytes:
    if (
        not isinstance(tenant_id, UUID)
        or not isinstance(source_id, UUID)
        or type(version) is not int
        or version < 1
    ):
        raise ValueError("invalid credential identity")
    return f"{tenant_id}|{source_id}|{version}".encode()


def seal_password(
    master: Secret, tenant_id: UUID, source_id: UUID, version: int, password: Secret
) -> Sealed:
    data = json.dumps({"password": password.reveal()}, ensure_ascii=False).encode()
    return seal(master, data, credential_aad(tenant_id, source_id, version))


def unseal_password(
    master: Secret, tenant_id: UUID, source_id: UUID, version: int, sealed: Sealed
) -> Secret:
    try:
        data = json.loads(unseal(master, sealed, credential_aad(tenant_id, source_id, version)))
        return database_password(data)
    except Exception:
        raise DecryptError("credential unavailable") from None
