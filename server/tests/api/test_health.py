"""健康检查(14 §8.1;14-30 的数据基座两项;15 T-10)。"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import cast

import httpx
import pytest

from datafoundation import __version__, startup
from datafoundation.bridge import protocol_health
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from tests.support.apptest import Client, NoDatabase, StaticReadiness, make_app
from tests.support.env import base_env

OK = dict.fromkeys(("database", "migrations", "master_key", "data_dirs", "extensions"), "ok")


def _get(path: str, readiness: StaticReadiness) -> tuple[int, dict[str, object], Client]:
    client = Client(make_app(readiness=readiness))
    try:
        response = client.get(path)
        return response.status_code, response.json(), client
    finally:
        client.close()


@pytest.mark.req("14:14-30")
def test_healthz_touches_nothing() -> None:
    status, body, _ = _get("/healthz", StaticReadiness(dict.fromkeys(OK, "db_unreachable")))
    assert (status, body) == (200, {"status": "ok"})


@pytest.mark.req("14:14-30")
def test_readyz_ready_shape() -> None:
    status, body, _ = _get("/readyz", StaticReadiness(OK, ["http_not_tls"]))
    assert status == 200
    assert body == {
        "status": "ready",
        "version": __version__,
        "checks": OK,
        "paired": True,
        "warnings": ["http_not_tls"],
    }


@pytest.mark.req("14:14-30")
def test_readyz_any_failed_check_is_503_with_category() -> None:
    status, body, _ = _get("/readyz", StaticReadiness(OK | {"database": "db_unreachable"}))
    assert status == 503
    assert body["status"] == "not_ready"
    assert body["checks"] == OK | {"database": "db_unreachable"}
    assert body["paired"] is False  # 库不可用时不读配对状态


@pytest.mark.req("14:14-30")
def test_extension_health_reflects_readiness_without_pairing_or_warnings() -> None:
    class Probe(StaticReadiness):
        async def paired(self) -> bool:
            raise AssertionError("extension health must not query pairing")

        async def warnings(self) -> list[str]:
            raise AssertionError("extension health must not probe worker or main program")

    client = Client(make_app(readiness=Probe(OK | {"database": "db_unreachable"})))
    try:
        response = client.get("/zens/v1/health")
        assert response.status_code == 200
        assert response.json()["status"] == "degraded"
        assert response.json()["message"] == "db_unreachable"
        assert response.headers["X-Request-ID"]
        assert response.headers["Content-Type"] == "application/json; charset=utf-8"
    finally:
        client.close()
    status, body, _ = _get(
        "/zens/v1/health", Probe(OK | {"database": "postgres://synthetic:never-echo@private"})
    )
    assert status == 200 and body["status"] == "degraded"
    assert body["message"] == "readiness_unavailable" and "never-echo" not in str(body)
    status, body, _ = _get("/zens/v1/health", Probe(OK))
    assert status == 200 and body["status"] == "ok" and "message" not in body
    assert body["protocol"] == {"min": "1.0", "max": "1.0"}
    missing = make_app()
    del missing.state.readiness
    client = Client(missing)
    try:
        unavailable = client.get("/zens/v1/health")
        assert unavailable.status_code == 200
        assert unavailable.json()["status"] == "degraded"
        assert unavailable.json()["message"] == "readiness_unavailable"
    finally:
        client.close()


@pytest.mark.req("14:14-30")
@pytest.mark.asyncio
async def test_extension_health_timeout_is_singleflight_and_no_stale_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SlowProbe(StaticReadiness):
        def __init__(self) -> None:
            super().__init__(OK)
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.completed = asyncio.Event()
            self.calls = 0
            self.cancelled = False
            self.current = dict(OK)

        async def checks(self) -> dict[str, str]:
            self.calls += 1
            snapshot = dict(self.current)
            if self.calls == 1:
                self.started.set()
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    self.cancelled = True
                    raise
                finally:
                    self.completed.set()
            return snapshot

    monkeypatch.setattr(protocol_health, "_HEALTH_TIMEOUT_SECONDS", 0.03, raising=False)
    probe = SlowProbe()
    app = make_app(readiness=probe)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://df.test"
    ) as client:
        first = asyncio.create_task(client.get("/zens/v1/health"))
        await asyncio.wait_for(probe.started.wait(), timeout=1)
        others = [asyncio.create_task(client.get("/zens/v1/health")) for _ in range(3)]
        timed_out = await asyncio.gather(first, *others)
        assert probe.calls == 1 and not probe.cancelled
        assert all(
            r.status_code == 200 and r.json()["message"] == "readiness_timeout" for r in timed_out
        )
        again = await client.get("/zens/v1/health")
        assert again.json()["message"] == "readiness_timeout" and probe.calls == 1
        probe.current["database"] = "db_unreachable"
        probe.release.set()
        await asyncio.wait_for(probe.completed.wait(), timeout=1)
        # The old successful probe had timed out. A new request checks afresh.
        recovered = await client.get("/zens/v1/health")
        assert recovered.json()["message"] == "db_unreachable" and probe.calls == 2
        probe.current["database"] = "ok"
        recovered = await client.get("/zens/v1/health")
        assert recovered.json()["status"] == "ok" and probe.calls == 3


@pytest.mark.asyncio
async def test_readiness_local_checks_share_one_owned_thread_after_cancellation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    calls: list[str] = []

    def disk(_root: Path, _role: Role) -> str | None:
        calls.append("dirs")
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(timeout=2):
            raise AssertionError("test local check never released")
        return None

    def extensions(_root: Path) -> str | None:
        calls.append("extensions")
        return None

    monkeypatch.setattr(startup, "check_data_dirs", disk)
    monkeypatch.setattr(startup, "check_extensions", extensions)
    readiness = startup.Readiness(
        load_settings(base_env(), Role.SERVER),
        cast(Database, NoDatabase()),
        Role.SERVER,
        tmp_path,
        tmp_path,
    )
    first = asyncio.create_task(readiness._local_checks())
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        second = asyncio.create_task(readiness._local_checks())
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert calls == ["dirs"] and not second.done()
        third = asyncio.create_task(readiness._local_checks())
        await asyncio.sleep(0)
        assert calls == ["dirs"] and not third.done()
    finally:
        release.set()
    assert await second == {"data_dirs": "ok", "extensions": "ok"}
    assert await third == {"data_dirs": "ok", "extensions": "ok"}
    assert calls == ["dirs", "extensions"]
    assert await readiness._local_checks() == {"data_dirs": "ok", "extensions": "ok"}
    assert calls == ["dirs", "extensions", "dirs", "extensions"]
