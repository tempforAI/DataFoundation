"""Same-origin browser application and sign-out (13 §2.3, §3.7).

Only the immutable build root is served. HTML is never taken from a request.
"""

from __future__ import annotations

import hmac
import re
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)

from datafoundation.api.errors import ApiError, error_response
from datafoundation.bridge.links import zens_web_url
from datafoundation.config import Settings
from datafoundation.store import Database
from datafoundation.tenancy.principal import session_token_hash

WEB_ROOT = Path("/opt/df/web")
_ASSET = re.compile(
    r"[A-Za-z0-9_.-]+-[A-Za-z0-9_-]{8,}\.(?:js|css|svg|png|jpg|jpeg|webp|woff2?|ico)"
)
_ROUTE = re.compile(r"[A-Za-z0-9_~./-]*")


def page_headers(settings: Settings, *, immutable: bool = False) -> dict[str, str]:
    origin = ""
    try:
        url = urlsplit(zens_web_url(settings))
        if (
            url.scheme in {"http", "https"}
            and url.hostname
            and url.username is None
            and url.password is None
            and re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", url.netloc)
        ):
            _ = url.port
            origin = " " + url.scheme + "://" + url.netloc
    except ValueError:
        pass
    headers = {
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; "
            "base-uri 'none'; form-action 'self'" + origin + "; frame-ancestors 'none'"
        ),
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
        "Cache-Control": "public, max-age=31536000, immutable" if immutable else "no-store",
    }
    if str(settings.public_url).startswith("https://"):
        headers["Strict-Transport-Security"] = "max-age=31536000"
    return headers


def _safe_file(root: Path, relative: Path) -> Path | None:
    path = root / relative
    # Production image is read-only; reject nested symbolic links even in a
    # misconfigured deployment. Never serve content outside the build root.
    if root.is_symlink() or any(
        (root / p).is_symlink() for p in relative.parents if p != Path(".")
    ):
        return None
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
        return None
    return path


async def end_session(db: Database, token: str) -> None:
    """Revoke only the presented browser session, even if organization data is stale."""
    if not token or len(token) > 256:
        return
    digest = session_token_hash(token)
    async with db.platform() as tx:
        found = await tx.fetchrow(
            "SELECT tenant_id, session_id FROM df.resolve_session($1)", digest
        )
    if found is None:
        return
    async with db.in_tenant(found["tenant_id"]) as tx:
        await tx.execute(
            """UPDATE df.web_sessions SET ended_at=clock_timestamp(),end_reason='logout'
               WHERE id=$1 AND token_hash=$2 AND ended_at IS NULL""",
            found["session_id"],
            digest,
        )


def create_web_router(settings: Settings, db: Database, root: Path = WEB_ROOT) -> APIRouter:
    router = APIRouter()

    @router.get("/", include_in_schema=False)
    @router.get("/app", include_in_schema=False)
    async def home_redirect() -> Response:
        return RedirectResponse("/app/", status_code=302, headers=page_headers(settings))

    @router.get("/app/{path:path}", include_in_schema=False)
    async def browser_app(path: str) -> Response:
        if path.startswith("assets/"):
            filename = path.removeprefix("assets/")
            if not _ASSET.fullmatch(filename):
                return PlainTextResponse("找不到该资源", 404, headers=page_headers(settings))
            asset = _safe_file(root, Path("assets") / filename)
            if asset is None:
                return error_response(
                    ApiError("not_found", "找不到该资源", headers=page_headers(settings))
                )
            return FileResponse(asset, headers=page_headers(settings, immutable=True))
        if (
            not _ROUTE.fullmatch(path)
            or any(part in {".", ".."} for part in path.split("/"))
            or "." in path.rsplit("/", 1)[-1]
        ):
            return PlainTextResponse("找不到该页面", 404, headers=page_headers(settings))
        index = _safe_file(root, Path("index.html"))
        if index is None:
            return error_response(
                ApiError(
                    "web_build_unavailable", "数据基座页面暂不可用", headers=page_headers(settings)
                )
            )
        return FileResponse(index, media_type="text/html", headers=page_headers(settings))

    @router.get("/sso/logged-out", include_in_schema=False)
    async def logged_out() -> Response:
        main = zens_web_url(settings)
        try:
            parsed = urlsplit(main)
            valid = parsed.scheme in {"http", "https"} and bool(parsed.hostname)
            valid = valid and parsed.username is None and parsed.password is None
        except ValueError:
            valid = False
        back = f'<p><a href="{escape(main, quote=True)}">回到主程序</a></p>' if valid else ""
        return HTMLResponse(
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>已退出</title>'
            "<h1>已退出数据基座</h1><p>主程序的登录状态不受影响。</p>"
            '<p><a href="/app/">再次进入</a></p>' + back + "</html>",
            headers=page_headers(settings),
        )

    @router.post("/sso/logout", include_in_schema=False)
    async def logout(request: Request) -> Response:
        names = request.app.state.cookie_names
        supplied = request.headers.get("x-csrf-token", "")
        csrf = request.cookies.get(names.csrf, "")
        if not supplied or not csrf or not hmac.compare_digest(supplied.encode(), csrf.encode()):
            return PlainTextResponse(
                "请求验证失败，请刷新页面", 403, headers=page_headers(settings)
            )
        await end_session(db, request.cookies.get(names.session, ""))
        response = Response(status_code=204, headers=page_headers(settings))
        secure = str(settings.public_url).startswith("https://")
        response.delete_cookie(
            names.session, path="/", secure=secure, httponly=True, samesite="lax"
        )
        response.delete_cookie(names.csrf, path="/", secure=secure, samesite="lax")
        return response

    return router
