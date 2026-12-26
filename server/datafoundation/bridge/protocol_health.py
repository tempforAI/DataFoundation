"""Unauthenticated pairing-time health check, bounded to real local readiness."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, FastAPI, Request

import datafoundation
from datafoundation.api.health import CHECK_NAMES, ReadinessProbe
from datafoundation.bridge.manifest import PROTOCOL_VERSION

router = APIRouter(prefix="/zens/v1")
_HEALTH_TIMEOUT_SECONDS = 2.0
# Only known safe local readiness categories may enter this unauthenticated
# response. Never include an exception, connection URL, file path or key.
_SAFE_FAILURES = {
    "db_unreachable",
    "pending",
    "db_identity_mismatch",
    "migration_downgrade",
    "migration_digest_mismatch",
    "migration_failed",
    "migration_pending",
    "master_key_mismatch",
    "data_dir_invalid",
    "lake_not_readonly",
    "extensions_mismatch",
}


class _HealthFlight:
    def __init__(self, app: FastAPI) -> None:
        # The app owns exactly one real readiness dependency, the same one
        # used by /readyz. No independent caller-supplied probe is retained.
        self.app = app
        self.task: asyncio.Task[str | None] | None = None
        self.started = 0.0

    async def _check(self) -> str | None:
        try:
            # Same actual checks as /readyz, without unrelated pairing/warnings
            # or a remote main-program/customer-system probe.
            readiness: ReadinessProbe = self.app.state.readiness
            checks = await readiness.checks()
            for name in CHECK_NAMES:
                result = checks.get(name)
                if result != "ok":
                    return (
                        result
                        if isinstance(result, str) and result in _SAFE_FAILURES
                        else ("readiness_unavailable")
                    )
            return None
        except Exception:  # noqa: BLE001 - public liveness response must stay sanitized
            return "readiness_unavailable"

    async def status(self) -> str | None:
        loop = asyncio.get_running_loop()
        task = self.task
        if task is None or task.done():
            self.started = loop.time()
            task = asyncio.create_task(self._check())
            self.task = task
        # All concurrent waiters share one deadline from the actual probe start.
        # A long-running probe remains owned; no request spawns another. Never
        # use a late "ok" after its deadline, and the next completed probe is
        # followed by a new real check rather than reusing a stale healthy result.
        deadline = self.started + _HEALTH_TIMEOUT_SECONDS
        if loop.time() >= deadline:
            return "readiness_timeout"
        try:
            async with asyncio.timeout_at(deadline):
                result = await asyncio.shield(task)
        except TimeoutError:
            return "readiness_timeout"
        return result if loop.time() < deadline else "readiness_timeout"


@router.get("/health", include_in_schema=False)
async def extension_health(request: Request) -> dict[str, object]:
    message: str | None
    if getattr(request.app.state, "readiness", None) is None:
        message = "readiness_unavailable"
    else:
        flight = getattr(request.app.state, "extension_health_flight", None)
        if not isinstance(flight, _HealthFlight):
            flight = _HealthFlight(request.app)
            request.app.state.extension_health_flight = flight
        message = await flight.status()
    body: dict[str, object] = {
        "status": "degraded" if message is not None else "ok",
        "version": datafoundation.__version__,
        "protocol": {"min": PROTOCOL_VERSION, "max": PROTOCOL_VERSION},
        "time": request.app.state.clock.now().isoformat(),
    }
    if message is not None:
        body["message"] = message
    return body
