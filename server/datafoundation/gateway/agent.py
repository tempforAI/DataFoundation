"""Trusted signed-MCP caller boundary (03 §13.1, 07 §2.3, 11 §1.2).

Only the verified MCP entry may construct this internal caller from token
claims; never construct from tool arguments or request metadata identity.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

from datafoundation.store import Tx

from .rewrite import GatewayError

_USER_SCOPES = frozenset({"openid", "ontology.read", "records.read", "authz.check"})


@dataclass(frozen=True)
class AgentCaller:
    tenant_id: UUID
    user_id: UUID
    installation_id: UUID
    client_id: UUID
    turn_id: UUID
    request_id: UUID
    tool: str
    scope: frozenset[str] = field(repr=False)
    exp: int
    zens_request_id: str = ""
    agent_key: str = ""
    agent_version: int | None = None
    trial: bool = False

    def validate(self) -> None:
        if (
            not all(
                isinstance(v, UUID)
                for v in (
                    self.tenant_id,
                    self.user_id,
                    self.installation_id,
                    self.client_id,
                    self.turn_id,
                    self.request_id,
                )
            )
            or self.tool not in {"sql_query", "api_fetch"}
            or not isinstance(self.scope, frozenset)
            or not self.scope <= _USER_SCOPES
            or type(self.exp) is not int
            or self.exp <= 0
            or not isinstance(self.zens_request_id, str)
            or not isinstance(self.agent_key, str)
            or len(self.zens_request_id) > 100
            or len(self.agent_key) > 100
            or (
                self.agent_version is not None
                and (
                    type(self.agent_version) is not int or not 0 <= self.agent_version <= 2**31 - 1
                )
            )
            or type(self.trial) is not bool
        ):
            raise GatewayError("unauthorized", "invalid signed caller")


async def active_agent(tx: Tx, caller: AgentCaller) -> str:
    """Recheck the actual installation, pairing, token freshness and member.

    Caller already passed Ed25519 signature, audience, tcl and turn binding at
    MCP ingress. agent.tools is service-only and must be approved by the live
    installation, not required in the representative token's user scopes.
    """
    caller.validate()
    row = await tx.fetchrow(
        """SELECT m.name,t.status AS tenant_status,i.status AS installation_status,
          i.scopes,i.synced_at>clock_timestamp()-interval '15 minutes' AS fresh,
          EXISTS(SELECT 1 FROM df.zens_link WHERE id=1 AND state='paired'
            AND client_id=$4) AS paired,
          to_timestamp($5)>clock_timestamp()-interval '60 seconds' AS token_current
        FROM df.tenants t JOIN df.zens_installations i ON i.tenant_id=t.id
        JOIN df.org_members m ON m.tenant_id=t.id
        WHERE t.id=$1 AND i.installation_id=$2 AND i.ext_key='df'
          AND m.id=$3 AND m.status='active'
        FOR SHARE OF i""",
        caller.tenant_id,
        caller.installation_id,
        caller.user_id,
        caller.client_id,
        caller.exp,
    )
    if row is None or not row["token_current"]:
        raise GatewayError("unauthorized", "signed caller unavailable")
    if row["tenant_status"] != "active":
        raise GatewayError("tenant_suspended", "tenant suspended")
    scopes = frozenset(row["scopes"])
    if (
        row["installation_status"] != "active"
        or not row["paired"]
        or not row["fresh"]
        or "agent.tools" not in scopes
        or not caller.scope <= scopes
    ):
        raise GatewayError("permission_denied", "installation unavailable")
    return str(row["name"])
