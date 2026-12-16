"""OpenAPI 导出(13 §2.6):只导 `/api/v1`、输出确定、接口目录路由关闭。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import APIRouter
from pydantic import BaseModel

from datafoundation.api import export_openapi


class Item(BaseModel):
    name: str


class Hidden(BaseModel):
    secret_shape: int


def _routers() -> list[APIRouter]:
    page = APIRouter(prefix="/api/v1")
    data_api = APIRouter(prefix="/open/v1")
    zens = APIRouter(prefix="/zens/v1")

    @page.get("/items")
    def list_items() -> list[Item]:
        return []

    @data_api.get("/rows")
    def rows() -> Hidden:
        return Hidden(secret_shape=1)

    @zens.get("/health")
    def health() -> dict[str, str]:
        return {}

    return [page, data_api, zens]


@pytest.mark.req("13:13-03")
def test_only_api_v1_routes_and_their_models_are_exported() -> None:
    schema = export_openapi.page_schema(export_openapi.build_app(_routers()))
    assert list(schema["paths"]) == ["/api/v1/items"]
    assert "Item" in schema["components"]["schemas"]
    assert "Hidden" not in schema["components"]["schemas"]


@pytest.mark.req("13:13-03")
def test_output_is_byte_for_byte_deterministic() -> None:
    first = export_openapi.render(export_openapi.page_schema(export_openapi.build_app(_routers())))
    second = export_openapi.render(export_openapi.page_schema(export_openapi.build_app(_routers())))
    assert first == second
    assert first.endswith("\n")
    assert json.loads(first)["info"]["title"] == export_openapi.TITLE


@pytest.mark.req("13:13-04")
def test_export_app_serves_no_api_directory() -> None:
    app = export_openapi.build_app(_routers())
    assert app.docs_url is None
    assert app.redoc_url is None
    assert app.openapi_url is None


def test_cli_writes_the_file(tmp_path: Path) -> None:
    out = tmp_path / "nested" / "openapi.json"
    assert export_openapi.main(["--out", str(out)]) == 0
    written = out.read_text(encoding="utf-8")
    assert "/api/v1/me" in json.loads(written)["paths"]  # P1-03 登记的第一条页面接口
    # 与仓库里的前端类型来源一致(13-03:服务上有的接口,类型里也有)。
    committed = Path(__file__).resolve().parents[3] / "web" / "src" / "api" / "openapi.json"
    assert written == committed.read_text(encoding="utf-8")
