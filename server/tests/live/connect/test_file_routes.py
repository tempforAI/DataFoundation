from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.config import Role, Settings, load_settings
from datafoundation.connect.files import routes
from datafoundation.store import Database
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant


@pytest.mark.live
@pytest.mark.req("06:C-30")
@pytest.mark.security
def test_real_multipart_upload_auth_csrf_worker_and_limits(
    migrated_db: MetaDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    (root / "incoming").mkdir()
    loaded = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )
    settings = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        other = await new_tenant(db)
        outsider = await new_member(db, other, identity="owner")
        for t in (tenant, other):
            async with db.in_tenant(t) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        source = uuid4()
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id)
                    VALUES($1,$2,'samples','Sample','file',1,$3)""",
                source,
                tenant,
                owner.user_id,
            )
        app = create_app(settings, db, StaticReadiness(), routers=[routes.router])
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as client:
            path = f"/api/v1/sources/{source}/files"

            def headers(token: str, csrf: bool = True) -> dict[str, str]:
                h = {"cookie": f"__Host-df_session={token}; __Host-df_csrf=csrf"}
                if csrf:
                    h["x-csrf-token"] = "csrf"
                return h

            files: dict[str, Any] = {
                "file": ("../../safe.csv", b"code;value\n001;1\n", "text/csv"),
                "options": (None, json.dumps({"delimiter": "auto"})),
            }
            assert (await client.post(path, files=files)).status_code == 401
            assert (
                await client.post(path, files=files, headers=headers(owner.token, False))
            ).status_code == 403
            unavailable = await client.post(path, files=files, headers=headers(owner.token))
            assert (
                unavailable.status_code == 409
                and unavailable.json()["error"]["code"] == "worker_required"
            )
            async with db.platform() as tx:
                await tx.execute(
                    """INSERT INTO df.df_worker_heartbeats
                        (worker_id,host,role,version,started_at,beat_at)
                        VALUES('fixture-worker','fixture','worker','test',
                        clock_timestamp(),clock_timestamp())"""
                )
            denied = await client.post(path, files=files, headers=headers(outsider.token))
            assert denied.status_code == 404
            monkeypatch.setattr(routes, "MAX_REQUEST", 200)
            rejected = await client.post(path, files=files, headers=headers(owner.token))
            assert rejected.status_code == 413
            # Independent actual-body cap with no Content-Length.
            multipart = (
                b'--abc\r\nContent-Disposition: form-data; name="file"; filename="x"\r\n\r\n'
                + b"x" * 300
                + b"\r\n--abc--\r\n"
            )

            async def stream() -> AsyncIterator[bytes]:
                yield multipart[:150]
                yield multipart[150:]

            streamed = await client.post(
                path,
                content=stream(),
                headers={
                    **headers(owner.token),
                    "content-type": "multipart/form-data; boundary=abc",
                },
            )
            assert streamed.status_code == 413
            monkeypatch.setattr(routes, "MAX_REQUEST", 110 * 1024 * 1024)
            uploaded = await client.post(path, files=files, headers=headers(owner.token))
            assert uploaded.status_code == 202, uploaded.text
            version = uploaded.json()["file_version_id"]
            view = await client.get(
                f"/api/v1/file-versions/{version}", headers=headers(owner.token)
            )
            assert view.status_code == 200 and view.json()["status"] == "uploaded"
            assert "original_path" not in view.json() and "/" not in view.json()["file_name"]
            hidden = await client.get(
                f"/api/v1/file-versions/{version}", headers=headers(outsider.token)
            )
            assert hidden.status_code == 404
            premature = await client.post(
                f"/api/v1/file-versions/{version}/land",
                headers=headers(owner.token),
                json={"sheets": [{"name": "CSV", "table_name": "sample"}]},
            )
            assert premature.status_code == 409

    run(with_db(migrated_db, body))
