"""错误体、请求编号与安全响应头(12 §1.6、§1.14、§5;02 §12;12-01、12-02、12-03)。"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator

import pytest
from fastapi import APIRouter
from pydantic import BaseModel

from datafoundation.api.error_codes import ERROR_STATUS
from datafoundation.api.errors import ApiError, error_body
from tests.support.apptest import Client, make_app
from tests.support.doc_errors import conflicting_codes, doc_error_codes


class Body(BaseModel):
    name: str
    size: int


def _probe_router() -> APIRouter:
    router = APIRouter(prefix="/probe")

    @router.post("/validate")
    def validate(body: Body) -> dict[str, str]:
        return {"name": body.name}

    @router.get("/boom")
    def boom() -> None:
        raise RuntimeError("postgresql://df_app:leaked-pw@db-host:5432/df is down")

    @router.get("/conflict")
    def conflict() -> None:
        raise ApiError("source_name_taken", "名称已存在", {"field": "name"})

    @router.get("/source-busy")
    def source_busy() -> None:
        raise ApiError("source_busy")

    @router.get("/engine-busy")
    def engine_busy() -> None:
        raise ApiError("engine_busy", headers={"retry-after": "20"})

    @router.get("/rate-limited")
    def rate_limited() -> None:
        raise ApiError("too_many_requests", headers={"Retry-After": "15"})

    @router.get("/echo-request-id")
    def echo() -> dict[str, str]:
        return {"ok": "1"}

    return router


@pytest.fixture
def client() -> Iterator[Client]:
    client = Client(make_app(routers=[_probe_router()]))
    yield client
    client.close()


@pytest.mark.req("12:12-03")
def test_error_code_table_matches_doc_12_section_5() -> None:
    documented = {code: status for code, (status, _) in doc_error_codes().items()}
    assert ERROR_STATUS == documented
    assert conflicting_codes() == []


def test_unknown_code_cannot_be_raised() -> None:
    with pytest.raises(ValueError, match="不在 12 §5"):
        ApiError("made_up_code")


def test_error_body_shape_has_no_request_id_and_omits_empty_details() -> None:
    assert error_body("not_found", "资源不存在") == {
        "error": {"code": "not_found", "message": "资源不存在"}
    }


@pytest.mark.req("12:12-01")
def test_every_response_has_a_generated_request_id_and_ignores_the_incoming_one(
    client: Client,
) -> None:
    forged = "11111111-1111-4111-8111-111111111111"
    seen = set()
    for path in ("/healthz", "/readyz", "/probe/echo-request-id", "/nowhere", "/probe/boom"):
        response = client.get(path, headers={"X-Request-ID": forged})
        rid = response.headers["x-request-id"]
        assert rid != forged
        assert uuid.UUID(rid).version == 4
        assert response.headers.get_list("x-request-id") == [rid]
        assert forged not in response.text
        assert rid not in response.text  # 错误体里没有请求编号
        assert response.headers["x-content-type-options"] == "nosniff"
        seen.add(rid)
    assert len(seen) == 5


def test_json_responses_are_not_cached(client: Client) -> None:
    assert client.get("/healthz").headers["cache-control"] == "no-store"


@pytest.mark.req("12:12-02")
def test_unknown_route_and_wrong_method_are_404_not_found(client: Client) -> None:
    for response in (client.get("/nowhere"), client.delete("/probe/validate")):
        assert response.status_code == 404
        assert response.json() == {"error": {"code": "not_found", "message": "资源不存在"}}


@pytest.mark.req("12:12-02")
def test_field_validation_is_422_with_field_details(client: Client) -> None:
    response = client.post("/probe/validate", json={"name": "x", "size": "big"})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_failed"
    assert [d["field"] for d in error["details"]] == ["size"]


def test_malformed_json_is_400_bad_request(client: Client) -> None:
    response = client.post(
        "/probe/validate", content=b"{not json", headers={"content-type": "application/json"}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_request"


def test_business_error_keeps_code_message_and_details(client: Client) -> None:
    response = client.get("/probe/conflict")
    assert response.status_code == ERROR_STATUS["source_name_taken"]
    assert response.json() == {
        "error": {
            "code": "source_name_taken",
            "message": "名称已存在",
            "details": {"field": "name"},
        }
    }


@pytest.mark.req("12:12-02")
def test_unhandled_exception_is_500_without_internal_detail(
    client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        response = client.get("/probe/boom")
    assert response.status_code == 500
    assert response.json() == {"error": {"code": "internal_error", "message": "服务器内部错误"}}
    assert "db-host" not in response.text and "leaked-pw" not in response.text
    assert any(r.getMessage() == "http.unhandled_error" for r in caplog.records)


@pytest.mark.req("12:12-22")
def test_nul_in_path_or_query_is_400(client: Client) -> None:
    assert client.get("/probe/echo-request-id?q=%00").status_code == 400
    assert client.get("/probe/echo%00x").json()["error"]["code"] == "bad_request"


def test_access_log_records_route_template_not_raw_path(
    client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="datafoundation.http"):
        client.post("/probe/validate?code=sso-secret", json={"name": "a", "size": 1})
    entries = [r for r in caplog.records if r.getMessage() == "http.request"]
    assert [getattr(r, "route", None) for r in entries] == ["/probe/validate"]
    assert all("sso-secret" not in str(vars(r)) for r in entries)


def test_api_docs_are_not_served(client: Client) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_busy_responses_real_fixed_delay_and_rate_limit_unchanged(client: Client) -> None:
    for code, path in (
        ("source_busy", "/probe/source-busy"),
        ("engine_busy", "/probe/engine-busy"),
    ):
        response = client.get(path)
        assert response.status_code == 429 and response.json()["error"]["code"] == code
        assert response.headers.get_list("Retry-After") == ["2"]
    assert client.get("/probe/rate-limited").headers.get_list("Retry-After") == ["15"]
