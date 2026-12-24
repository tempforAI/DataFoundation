from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest

from datafoundation.api import routes as api_routes
from datafoundation.connect.files import routes
from datafoundation.connect.files.preflight import FileFailure
from datafoundation.connect.files.service import UploadOptions
from datafoundation.connect.files.snapshot import Selection
from datafoundation.connect.repository import SourceConflict
from datafoundation.policy.decision import PolicyError
from datafoundation.tenancy.principal import Principal
from tests.support.apptest import make_app

TENANT, USER, SOURCE, VERSION, JOB = (UUID(int=i) for i in range(1, 6))
NOW = datetime(2026, 12, 24, tzinfo=UTC)
PRINCIPAL = Principal(
    TENANT,
    "test",
    "active",
    UUID(int=6),
    USER,
    "Owner",
    "owner@example.test",
    "owner",
    frozenset(),
    frozenset({"df.source.manage"}),
    None,
    NOW,
)
HEADERS = {"cookie": "__Host-df_session=test; __Host-df_csrf=csrf", "x-csrf-token": "csrf"}


class RecordingService:
    def __init__(self) -> None:
        self.fail: Exception | None = None
        self.data = b""
        self.options: UploadOptions | None = None
        self.selection: tuple[Selection, ...] = ()

    def check(self) -> None:
        if self.fail:
            raise self.fail

    async def prepare_upload(self, principal: Principal, source: UUID) -> None:
        assert principal == PRINCIPAL and source == SOURCE
        self.check()

    async def upload(
        self,
        principal: Principal,
        source: UUID,
        filename: str,
        chunks: AsyncIterator[bytes],
        options: UploadOptions,
    ) -> UUID:
        assert principal == PRINCIPAL and source == SOURCE and filename
        self.check()
        self.data = b"".join([part async for part in chunks])
        self.options = options
        return VERSION

    async def view(self, principal: Principal, version: UUID) -> dict[str, Any]:
        assert principal == PRINCIPAL and version == VERSION
        self.check()
        return {
            "id": VERSION,
            "source_id": SOURCE,
            "file_name": "x.csv",
            "size_bytes": len(self.data),
            "sha256": "0" * 64,
            "format": "csv",
            "encoding": "utf-8",
            "encoding_confidence": 1.0,
            "options": {},
            "sheets": [],
            "status": "ready",
            "error_code": "",
            "error_details": None,
            "job_id": JOB,
            "created_at": NOW,
            "parsed_at": NOW,
            "original_deleted_at": None,
        }

    async def reparse(self, principal: Principal, version: UUID, options: UploadOptions) -> UUID:
        self.check()
        self.options = options
        return JOB

    async def land(
        self,
        principal: Principal,
        version: UUID,
        selections: tuple[Selection, ...],
        *,
        write_mode: str,
    ) -> UUID:
        self.check()
        self.selection = selections
        return JOB


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> tuple[httpx.AsyncClient, RecordingService]:
    app = make_app(routers=[routes.router])
    svc = RecordingService()

    async def principal(*args: Any) -> Principal:
        return PRINCIPAL

    monkeypatch.setattr(api_routes, "resolve_session", principal)
    monkeypatch.setattr(routes, "_service", lambda request: svc)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://df.test")
    return client, svc


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_page_route_recording_multipart_and_actions(
    setup: tuple[httpx.AsyncClient, RecordingService],
) -> None:
    client, svc = setup
    async with client:
        response = await client.post(
            f"/api/v1/sources/{SOURCE}/files",
            headers=HEADERS,
            files={
                "file": ("x.csv", b"data"),
                "options": (None, '{"delimiter":";","header":"false"}'),
            },
        )
        assert response.status_code == 202 and svc.data == b"data"
        assert svc.options and not svc.options.header and svc.options.delimiter == ";"
        version = f"/api/v1/file-versions/{VERSION}"
        assert (await client.get(version, headers=HEADERS)).status_code == 200
        assert (
            await client.post(
                version + "/reparse", headers=HEADERS, json={"options": {"encoding": "gb18030"}}
            )
        ).status_code == 202
        assert svc.options and svc.options.encoding == "gb18030"
        assert (
            await client.post(
                version + "/land",
                headers=HEADERS,
                json={"sheets": [{"name": "CSV", "table_name": "orders"}]},
            )
        ).status_code == 202
        assert svc.selection == (Selection("orders", "CSV"),)


@pytest.mark.security
@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_page_route_recording_bad_requests(
    setup: tuple[httpx.AsyncClient, RecordingService], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, svc = setup
    path = f"/api/v1/sources/{SOURCE}/files"
    async with client:
        assert (
            await client.post(path, headers=HEADERS, content=b"not-multipart")
        ).status_code == 400
        bad_files: tuple[Any, ...] = (
            {"file": ("a.csv", b"a"), "options": (None, "bad-json")},
            {"file": ("a.csv", b"a"), "options": (None, '{"unexpected":true}')},
            {"bad": ("a.csv", b"a")},
            {"file": (None, "not-a-file")},
            {"file": ("a.csv", b"a"), "options": ("bad.txt", b"x")},
            [("file", ("a.csv", b"a")), ("file", ("b.csv", b"b"))],
        )
        for files in bad_files:
            assert (await client.post(path, headers=HEADERS, files=files)).status_code == 400
        monkeypatch.setattr(routes, "MAX_REQUEST", 100)
        assert (
            await client.post(path, headers=HEADERS, files={"file": ("a", b"x" * 100)})
        ).status_code == 413

        async def chunks() -> AsyncIterator[bytes]:
            yield b'--abc\r\nContent-Disposition: form-data; name="file"; filename="x"\r\n\r\n'
            yield b"x" * 150 + b"\r\n--abc--\r\n"

        assert (
            await client.post(
                path,
                headers={**HEADERS, "content-type": "multipart/form-data; boundary=abc"},
                content=chunks(),
            )
        ).status_code == 413
        monkeypatch.setattr(routes, "MAX_REQUEST", 110 * 1024 * 1024)
        version = f"/api/v1/file-versions/{VERSION}"
        assert (
            await client.post(
                version + "/land",
                headers=HEADERS,
                json={
                    "sheets": [
                        {"name": "CSV", "table_name": "orders", "column_overrides": {"x": 1}}
                    ]
                },
            )
        ).status_code == 422
        assert (
            await client.post(
                version + "/reparse", headers=HEADERS, json={"options": {"write_mode": "append"}}
            )
        ).status_code == 422
        for error, status in (
            (FileFailure("worker_required"), 409),
            (SourceConflict("source_not_found"), 404),
            (PolicyError("fixture"), 403),
            (FileFailure("not_registered"), 422),
        ):
            svc.fail = error
            assert (
                await client.post(path, headers=HEADERS, files={"file": ("a", b"x")})
            ).status_code == status
            assert (await client.get(version, headers=HEADERS)).status_code == status
            assert (
                await client.post(version + "/reparse", headers=HEADERS, json={"options": {}})
            ).status_code == status
            assert (
                await client.post(
                    version + "/land",
                    headers=HEADERS,
                    json={"sheets": [{"name": "CSV", "table_name": "orders"}]},
                )
            ).status_code == status
