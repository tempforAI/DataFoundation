"""健康检查(14 §8.1;14-30 的数据基座两项;15 T-10)。"""

from __future__ import annotations

import pytest

from datafoundation import __version__
from tests.support.apptest import Client, StaticReadiness, make_app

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
    assert body["checks"] == OK | {"database": "db_unreachable"}  # type: ignore[comparison-overlap]
    assert body["paired"] is False  # 库不可用时不读配对状态
