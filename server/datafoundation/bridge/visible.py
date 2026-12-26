"""ZenS authoritative visibility checks; never reconstruct main-program policy."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.paths import Endpoint

MAX_VISIBLE = 20_000


class VisibleError(Exception):
    def __init__(self) -> None:
        super().__init__("invalid_visible_response")


def _strings(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise VisibleError()
    if len(set(value)) != len(value):
        raise VisibleError()
    return tuple(value)


def _version(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise VisibleError()
    return value


@dataclass(frozen=True)
class VisibleSet:
    authz_version: int
    unrestricted: bool
    hidden_properties: tuple[str, ...]
    # Identity values are matching inputs, not UI/display data.
    values: tuple[str | tuple[str, ...], ...] = field(repr=False)


def _request(object_key: str, user: UUID | None, service: bool) -> dict[str, Any]:
    if not object_key or len(object_key) > 128 or service != (user is not None):
        raise VisibleError()
    value: dict[str, Any] = {"object": object_key}
    if user is not None:
        value["user_id"] = str(user)
    return value


async def check_visible(
    client: ZensClient,
    token: str,
    object_key: str,
    ids: list[UUID],
    *,
    service: bool = False,
    user: UUID | None = None,
    action: str = "view",
) -> tuple[int, tuple[UUID, ...]]:
    if (
        not 1 <= len(ids) <= 1000
        or len(set(ids)) != len(ids)
        or action not in ("view", "edit", "delete")
    ):
        raise VisibleError()
    body = _request(object_key, user, service) | {
        "mode": "check",
        "ids": [str(x) for x in ids],
        "action": action,
    }
    result = await client.request(Endpoint.AUTHZ_VISIBLE, bearer=token, body=body)
    if result.get("mode") != "check":
        raise VisibleError()
    version = _version(result.get("authz_version"))
    raw = _strings(result.get("visible"))
    requested = [str(x) for x in ids]
    if tuple(x for x in requested if x in raw) != raw:
        raise VisibleError()
    return version, tuple(UUID(x) for x in raw)


async def list_visible(
    client: ZensClient,
    token: str,
    object_key: str,
    *,
    service: bool = False,
    user: UUID | None = None,
    match: str = "record_id",
) -> VisibleSet:
    if match not in ("record_id", "identity"):
        raise VisibleError()
    base = _request(object_key, user, service) | {"mode": "list", "match": match, "limit": 5000}
    for _ in range(3):
        cursor: str | None = None
        visited: set[str] = set()
        items: list[str | tuple[str, ...]] = []
        version: int | None = None
        hidden: tuple[str, ...] = ()
        while True:
            body = base | ({"cursor": cursor} if cursor is not None else {})
            result = await client.request(Endpoint.AUTHZ_VISIBLE, bearer=token, body=body)
            if (
                result.get("mode") != "list"
                or result.get("object") != object_key
                or result.get("match") != match
            ):
                raise VisibleError()
            current = _version(result.get("authz_version"))
            properties = _strings(result.get("hidden_properties"))
            if version is not None and version != current:
                break
            if version is not None and properties != hidden:
                raise VisibleError()
            version, hidden = current, properties
            unrestricted = result.get("unrestricted")
            raw, next_cursor = result.get("items"), result.get("next_cursor")
            if type(unrestricted) is not bool or not isinstance(raw, list):
                raise VisibleError()
            if unrestricted:
                if items or raw or next_cursor is not None:
                    raise VisibleError()
                return VisibleSet(version, True, hidden, ())
            for entry in raw:
                if match == "record_id":
                    if not isinstance(entry, str):
                        raise VisibleError()
                    try:
                        if str(UUID(entry)) != entry:
                            raise ValueError()
                    except ValueError:
                        raise VisibleError() from None
                    items.append(entry)
                else:
                    if (
                        not isinstance(entry, list)
                        or not entry
                        or not all(isinstance(x, str) and x for x in entry)
                    ):
                        raise VisibleError()
                    items.append(tuple(entry))
            if len(items) > MAX_VISIBLE or len(set(items)) != len(items):
                raise VisibleError()
            if next_cursor is None:
                return VisibleSet(version, False, hidden, tuple(items))
            if (
                not isinstance(next_cursor, str)
                or not next_cursor
                or next_cursor in visited
                or not raw
            ):
                raise VisibleError()
            visited.add(next_cursor)
            cursor = next_cursor
    raise VisibleError()
