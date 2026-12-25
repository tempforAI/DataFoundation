"""HTTP secret slots sealed under the same tenant/source/version contract."""

from __future__ import annotations

import json
import re
from uuid import UUID

from datafoundation.config import Secret
from datafoundation.connect.credentials import credential_aad
from datafoundation.store.key_epoch_db import DbKeyring
from datafoundation.store.sealing import DecryptError, Sealed

_SLOT = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def seal_slots(
    ring: DbKeyring, tenant: UUID, source: UUID, version: int, slots: dict[str, Secret]
) -> Sealed:
    if not slots or len(slots) > 20 or any(not _SLOT.fullmatch(k) for k in slots):
        raise ValueError("invalid HTTP credential slots")
    if any(not isinstance(v, Secret) or len(v.reveal()) > 16384 for v in slots.values()):
        raise ValueError("invalid HTTP credential value")
    data = json.dumps({"kind": "http_api", "slots": {k: v.reveal() for k, v in slots.items()}})
    return ring.seal_active(data.encode(), credential_aad(tenant, source, version))


def unseal_slots(
    ring: DbKeyring, tenant: UUID, source: UUID, version: int, sealed: Sealed
) -> dict[str, Secret]:
    try:
        data = json.loads(ring.open(sealed, credential_aad(tenant, source, version)))
        if data.get("kind") != "http_api" or set(data) != {"kind", "slots"}:
            raise ValueError
        slots = data["slots"]
        if (
            not isinstance(slots, dict)
            or not slots
            or len(slots) > 20
            or any(
                not isinstance(k, str)
                or not _SLOT.fullmatch(k)
                or not isinstance(v, str)
                or len(v) > 16384
                for k, v in slots.items()
            )
        ):
            raise ValueError
        return {k: Secret(v) for k, v in slots.items()}
    except Exception:
        raise DecryptError("credential unavailable") from None
