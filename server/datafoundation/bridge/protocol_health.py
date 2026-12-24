"""Unauthenticated pairing-time health check. Does not use network or slow dependencies."""

from __future__ import annotations

from fastapi import APIRouter, Request

import datafoundation
from datafoundation.bridge.manifest import PROTOCOL_VERSION

router = APIRouter(prefix="/zens/v1")


@router.get("/health", include_in_schema=False)
async def extension_health(request: Request) -> dict[str, object]:
    return {
        "status": "ok",
        "version": datafoundation.__version__,
        "protocol": {"min": PROTOCOL_VERSION, "max": PROTOCOL_VERSION},
        "time": request.app.state.clock.now().isoformat(),
    }
