"""Phase-one table-level lineage page API; registration is owned by app assembly."""

from typing import Annotated

from fastapi import APIRouter, Query, Request

from datafoundation.api.errors import ApiError
from datafoundation.api.routes import API_PREFIX, RouteSpec, current_principal, page_route
from datafoundation.connect.repository import SourceConflict
from datafoundation.pipeline.lineage_read import Direction, GraphOut, LineageRead, parse_node
from datafoundation.policy.decision import PolicyError
from datafoundation.store import StoreError

router = APIRouter(prefix=API_PREFIX)
_READ = RouteSpec(feature="df.catalog.view", mutating=False)


@page_route(router, "GET", "/lineage/graph", spec=_READ, response_model=GraphOut)
async def graph(
    request: Request,
    node: Annotated[str, Query(max_length=64)],
    direction: Direction = "both",
    depth: Annotated[int, Query(ge=1, le=10)] = 2,
) -> GraphOut:
    try:
        return await LineageRead(request.app.state.db).graph(
            current_principal(request), parse_node(node), direction, depth
        )
    except SourceConflict as exc:
        raise ApiError(
            "permission_denied" if str(exc) == "permission_denied" else "resource_not_found"
        ) from None
    except PolicyError:
        raise ApiError("permission_denied") from None
    except StoreError as exc:
        if exc.sqlstate == "40001":
            raise ApiError("permission_denied") from None
        raise
