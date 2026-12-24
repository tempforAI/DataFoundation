"""Unmounted SSO router factory; application composition supplies trusted dependencies."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response

from datafoundation.bridge.client import BridgeError
from datafoundation.bridge.sso import LoginError, SsoFlow

_HEADERS = {
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}


def create_sso_router(flow: SsoFlow) -> APIRouter:
    router = APIRouter(prefix="/sso")
    prefix = "__Host-" if flow.secure else ""
    transient = prefix + "df_login"
    session = prefix + "df_session"
    csrf = prefix + "df_csrf"

    def error_response() -> Response:
        response = PlainTextResponse(
            "Unable to sign in through the main application.", status_code=400, headers=_HEADERS
        )
        response.delete_cookie(
            transient, path="/", secure=flow.secure, httponly=True, samesite="lax"
        )
        return response

    async def start(target: str, issuer: str | None, client_id: str | None) -> Response:
        try:
            value = await flow.begin(target, issuer=issuer, client_id=client_id)
        except LoginError:
            return error_response()
        response = RedirectResponse(value.authorize_url, status_code=302, headers=_HEADERS)
        response.set_cookie(
            transient,
            value.transaction_cookie,
            secure=flow.secure,
            httponly=True,
            samesite="lax",
            path="/",
            max_age=600,
        )
        return response

    @router.get("/login", include_in_schema=False)
    async def login(target: str = "/app/") -> Response:
        return await start(target, None, None)

    @router.get("/initiate", include_in_schema=False)
    async def initiate(
        iss: str = "", client_id: str = "", target_link_uri: str = "/app/"
    ) -> Response:
        return await start(target_link_uri, iss, client_id)

    @router.get("/callback", include_in_schema=False)
    async def callback(
        request: Request,
        state: str = "",
        iss: str = "",
        code: str | None = None,
        error: str | None = None,
    ) -> Response:
        if any(
            len(request.query_params.getlist(key)) > 1 for key in ("state", "iss", "code", "error")
        ):
            return error_response()
        try:
            result = await flow.complete(
                request.cookies.get(transient, ""), state=state, issuer=iss, code=code, error=error
            )
        except (LoginError, BridgeError):
            return error_response()
        response = RedirectResponse(result.target, status_code=302, headers=_HEADERS)
        response.delete_cookie(
            transient, path="/", secure=flow.secure, httponly=True, samesite="lax"
        )
        response.set_cookie(
            session,
            result.session_cookie,
            secure=flow.secure,
            httponly=True,
            samesite="lax",
            path="/",
            max_age=28800,
        )
        response.set_cookie(
            csrf,
            result.csrf_cookie,
            secure=flow.secure,
            httponly=False,
            samesite="lax",
            path="/",
            max_age=28800,
        )
        return response

    return router
