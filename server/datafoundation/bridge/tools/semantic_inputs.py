"""Reserved P3-07 pure boundary: no tool registration or execution.

The caller and actor MUST already originate in trusted verified envelope and
current, tenant-transaction policy acquisition. Shape agreement is necessary,
not sufficient to authenticate either. Until P3-04/P3-05 are integrated with
that actual acquisition, this module cannot issue an authorized query, package
or tool response; no model, SQL, persistence or network operation is present.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta

from datafoundation.bridge.tools.service import Caller
from datafoundation.policy.decision import PolicyPrincipal
from datafoundation.semantic.simple_compile import SimpleQuery

_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_DIM = re.compile(r"[a-z][a-z0-9_]{0,63}\.[a-z][a-z0-9_]{0,63}\Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_USER_SCOPES = frozenset({"openid", "ontology.read", "records.read", "authz.check"})
_QUERY_KEYS = frozenset({"metrics", "group_by", "from", "to", "limit", "compare", "where"})


class SemanticInputInvalid(ValueError):
    """Fixed reason only; do not echo unknown input, names or query text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)


def _actor_agreement(caller: Caller, actor: PolicyPrincipal, now: datetime, *, tool: str) -> None:
    if (
        caller.name != tool
        or actor.kind != "member"
        or actor.channel != "agent"
        or actor.tenant_id != caller.tenant
        or actor.user_id != caller.user
        or actor.user_id is None
        or actor.app_id is not None
        or caller.client_id is None
        or not isinstance(caller.scope, frozenset)
        or not caller.scope <= _USER_SCOPES
        or type(caller.exp) is not int
        or now.utcoffset() is None
        or caller.exp <= now.timestamp()
    ):
        raise SemanticInputInvalid("unauthorized")


def simple_query_input(
    caller: Caller,
    actor: PolicyPrincipal,
    args: Mapping[str, object],
    *,
    now: datetime,
) -> SimpleQuery:
    """Only the existing P3-04 simple compiler's genuinely supported subset.

    P3-07 §4.6 resolves labels/synonyms among currently discoverable metrics
    before compiling. This atom is restricted to an exact canonical key and
    explicit absolute dates; it is not the public tool and does not perform
    discovery, query authorization, compilation or execution.
    """
    _actor_agreement(caller, actor, now, tool="metric_query")
    if not {"metrics", "from", "to"} <= set(args) or not set(args) <= _QUERY_KEYS:
        raise SemanticInputInvalid("metric_query_unsupported")
    metrics, dimensions = args["metrics"], args.get("group_by", [])
    if (
        type(metrics) is not list
        or len(metrics) != 1
        or type(metrics[0]) is not str
        or not _KEY.fullmatch(metrics[0])
        or type(dimensions) is not list
        or len(dimensions) > 3
        or any(type(d) is not str or not _DIM.fullmatch(d) for d in dimensions)
        or len(set(dimensions)) != len(dimensions)
        or args.get("compare", "none") != "none"
        or args.get("where", []) != []
    ):
        raise SemanticInputInvalid("metric_query_unsupported")
    first, last = args["from"], args["to"]
    if (
        type(first) is not str
        or type(last) is not str
        or not _DATE.fullmatch(first)
        or not _DATE.fullmatch(last)
    ):
        raise SemanticInputInvalid("metric_query_invalid")
    try:
        start = date.fromisoformat(first)
        end = date.fromisoformat(last) + timedelta(days=1)
    except (ValueError, OverflowError):
        raise SemanticInputInvalid("metric_query_invalid") from None
    limit = args.get("limit", 50)
    if not 0 < (end - start).days <= 3660 or type(limit) is not int or not 1 <= limit <= 200:
        raise SemanticInputInvalid("metric_query_invalid")
    return SimpleQuery(metrics[0], tuple(dimensions), start, end, limit)


def unavailable_draft(caller: Caller, actor: PolicyPrincipal, *, now: datetime, tool: str) -> None:
    """No package producer exists; never report a saved or trialled draft.

    P3-05's current dashboard compiler requires dashboard-channel policy.
    Replacing the signed agent-channel actor to satisfy it would be wrong.
    Metric-draft also needs live df.metric.manage, dataset query, checked
    semantic document preview and actual owner-bound draft package storage.
    """
    if tool not in {"metric_draft", "dashboard_draft"}:
        raise SemanticInputInvalid("unauthorized")
    _actor_agreement(caller, actor, now, tool=tool)
    raise SemanticInputInvalid("semantic_draft_unavailable")
