"""对外错误体的唯一构造点(02 §12;12 §1.6、§5;架构守卫 `error-body`)。

形状 `{"error": {"code", "message", "details"?}}`:`details` 为空时整个键缺省;
**错误体里没有请求编号**(只在响应头 `X-Request-ID`,12-01);
一个码只对应一个 HTTP 状态(`error_codes.ERROR_STATUS`)。

业务代码抛 `ApiError(code, message, details)`;框架自身的异常在这里换算:
- 请求体字段校验失败 → 422 `validation_failed`,`details = [{field, message}]`;
  JSON 不合法 → 400 `bad_request`;
- 路由不存在、方法不对 → 404 `not_found`(12 §5.1;405 只用于静态托管路径);
- 其余未处理的异常由 `api.middleware` 兜成 500 `internal_error`「服务器内部错误」,原因只写日志。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from datafoundation.api.error_codes import ERROR_STATUS

Details = Mapping[str, Any] | Sequence[Mapping[str, Any]] | None

# 12 §5.1 通用码的缺省提示语(页面直接显示;不含任何内部信息)。
DEFAULT_MESSAGES: dict[str, str] = {
    "bad_request": "请求不合法",
    "unauthorized": "未登录或登录已失效",
    "tenant_suspended": "本机构的数据基座已停用",
    "permission_denied": "没有权限",
    "not_found": "资源不存在",
    "method_not_allowed": "不支持的请求方法",
    "validation_failed": "字段校验失败",
    "too_many_requests": "请求过于频繁,请稍后再试",
    "internal_error": "服务器内部错误",
    "csrf_failed": "请求校验失败,请刷新页面后重试",
}


class ApiError(Exception):
    def __init__(
        self,
        code: str,
        message: str | None = None,
        details: Details = None,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        if code not in ERROR_STATUS:
            raise ValueError(f"错误码 {code} 不在 12 §5 错误码总表里")
        self.code = code
        self.status = ERROR_STATUS[code]
        self.message = message or DEFAULT_MESSAGES.get(code, code)
        self.details = details
        self.headers = dict(headers or {})
        if code in {"source_busy", "engine_busy"}:
            # Fixed retry delay in 06 §4.5 and 07 §22.5. Avoid duplicate
            # case-insensitive header names if a caller supplied its own.
            self.headers = {k: v for k, v in self.headers.items() if k.lower() != "retry-after"}
            self.headers["Retry-After"] = "2"
        super().__init__(code)


def error_body(code: str, message: str, details: Details = None) -> dict[str, Any]:
    inner: dict[str, Any] = {"code": code, "message": message}
    if details:
        inner["details"] = details if isinstance(details, Mapping) else list(details)
    return {"error": inner}


def error_response(error: ApiError) -> JSONResponse:
    return JSONResponse(
        error_body(error.code, error.message, error.details),
        status_code=error.status,
        headers=error.headers or None,
    )


def internal_error_response() -> JSONResponse:
    return error_response(ApiError("internal_error"))


def _field(loc: Sequence[Any]) -> str:
    parts = [str(p) for p in loc if p not in ("body", "query", "path", "header", "cookie")]
    return ".".join(parts) or str(loc[0] if loc else "")


async def _on_api_error(_request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, ApiError):  # 注册时已按类型分派,这里只为收窄类型
        raise exc
    return error_response(exc)


async def _on_validation(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):  # 注册时已按类型分派,这里只为收窄类型
        raise exc
    errors = exc.errors()
    if any(e.get("type") == "json_invalid" for e in errors):
        return error_response(ApiError("bad_request", "请求体不是合法的 JSON"))
    details = [
        {"field": _field(e.get("loc", ())), "message": str(e.get("msg", ""))} for e in errors
    ]
    code = (
        "ai_settings_invalid"
        if request.method == "PUT" and request.url.path == "/api/v1/ai/settings"
        else "validation_failed"
    )
    return error_response(ApiError(code, details=details))


async def _on_http(_request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, StarletteHTTPException):  # 注册时已按类型分派,这里只为收窄类型
        raise exc
    if exc.status_code in (404, 405):
        return error_response(ApiError("not_found"))
    if exc.status_code == 401:
        return error_response(ApiError("unauthorized"))
    if exc.status_code == 403:
        return error_response(ApiError("permission_denied"))
    if exc.status_code == 429:
        return error_response(ApiError("too_many_requests"))
    if 400 <= exc.status_code < 500:
        return error_response(ApiError("bad_request"))
    return internal_error_response()


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, _on_api_error)
    app.add_exception_handler(RequestValidationError, _on_validation)
    app.add_exception_handler(StarletteHTTPException, _on_http)
