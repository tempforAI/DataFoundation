"""分页夹具:《06》§5.3 的六种分页各一个,外加三种坏行为(`06:C-21`)。

数据是 `total` 条确定的记录(`{"id": 1, "name": "item-0001", ...}`),缺省 23 条,
故意不是页大小的整数倍。
参数既可放查询串,也可放 POST 体(规格里 `in: body`)。

坏行为:`cursor_loop`(第三页起游标回到第二页的值 → `pagination_loop`)、`next_url_foreign` 与
`link_foreign`(下一页地址指向别的主机 → `protocol_error`)。
"""

from __future__ import annotations

import base64
from typing import Any
from urllib.parse import urlencode

from tests.fixtures.httpkit import Request, Response, error, json_response

PAGING_KINDS = ("none", "offset", "page", "cursor", "next_url", "link_header")
BAD_PAGING = ("cursor_loop", "next_url_foreign", "link_foreign")
FOREIGN_BASE = "http://elsewhere.invalid"  # RFC 6761 保留域名:永远解析不到


def records(total: int) -> list[dict[str, Any]]:
    return [
        {
            "id": i,
            "name": f"item-{i:04d}",
            "amount": round(i * 1.5, 2),
            "updated_at": f"2026-12-{1 + i % 15:02d}T08:00:00Z",
        }
        for i in range(1, total + 1)
    ]


def _params(request: Request) -> dict[str, Any]:
    if request.method == "POST" and request.body:
        doc = request.json()
        if isinstance(doc, dict):
            return {**request.query, **doc}
    return dict(request.query)


def _int(params: dict[str, Any], name: str, default: int) -> int:
    value = params.get(name, default)
    return int(value)


def _encode(offset: int) -> str:
    return base64.urlsafe_b64encode(f"o:{offset}".encode()).decode().rstrip("=")


def _decode(cursor: str) -> int:
    raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    return int(raw.removeprefix("o:"))


def serve(kind: str, request: Request, prefix: str, total: int) -> Response:
    """`prefix` 是该分页端点的路径(拼下一页地址用)。"""
    rows = records(total)
    p = _params(request)
    try:
        if kind == "none":
            return json_response(rows)
        if kind == "offset":
            offset, limit = _int(p, "offset", 0), _int(p, "limit", 10)
            return json_response({"items": rows[offset : offset + limit], "total": total})
        if kind == "page":
            page, size = _int(p, "page", 1), _int(p, "size", 10)
            pages = (total + size - 1) // size
            chunk = rows[(page - 1) * size : page * size]
            return json_response({"data": {"list": chunk, "total": total, "pages": pages}})
        if kind in ("cursor", "cursor_loop"):
            return _cursor(kind, p, rows)
        if kind in ("next_url", "next_url_foreign", "link_header", "link_foreign"):
            return _linked(kind, request, p, rows, prefix)
    except (ValueError, TypeError):
        return error(400, "bad_request", "分页参数不是整数或游标无法解析")
    return error(404, "not_found", f"没有分页方式 {kind}")


def _cursor(kind: str, p: dict[str, Any], rows: list[dict[str, Any]]) -> Response:
    limit = _int(p, "limit", 10)
    start = _decode(str(p["cursor"])) if p.get("cursor") else 0
    chunk = rows[start : start + limit]
    nxt = start + limit
    if kind == "cursor_loop" and start >= limit:
        nxt = limit  # 第二页之后又给回第二页的游标
    cursor = _encode(nxt) if nxt < len(rows) else None
    return json_response({"items": chunk, "next_cursor": cursor})


def _linked(
    kind: str, request: Request, p: dict[str, Any], rows: list[dict[str, Any]], prefix: str
) -> Response:
    after, limit = _int(p, "after", 0), _int(p, "limit", 10)
    chunk = rows[after : after + limit]
    nxt = after + limit
    base = FOREIGN_BASE if kind.endswith("_foreign") else request.base
    # 下一页地址保留本次的其他查询参数(如 total),只换 after 与 limit
    query = urlencode({**request.query, "after": nxt, "limit": limit})
    url = f"{base}{prefix}?{query}" if nxt < len(rows) else None
    if kind.startswith("next_url"):
        return json_response({"results": chunk, "next": url})
    headers = {"Link": f'<{url}>; rel="next"'} if url else {}
    return json_response(chunk, headers=headers)
