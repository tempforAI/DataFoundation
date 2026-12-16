"""按 03 §2.2 签四种令牌:服务账号访问、代表用户访问、身份、调用。

寿命:服务账号 600 秒;统一登录代表令牌与身份令牌 300 秒;
工具调用、动作执行的代表令牌与调用令牌 120 秒。
签发时刻取 `stub.token_now()`(可经控制接口偏移,供时钟容差用例,17 §5.1「时钟偏移」)。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tests.stubs.zens_stub import tokens
from tests.stubs.zens_stub.manifest import SCOPES, USER_SCOPES
from tests.stubs.zens_stub.state import Installation, Member

if TYPE_CHECKING:
    from tests.stubs.zens_stub.app import ZensStub

SA_LIFETIME = 600
SSO_LIFETIME = 300
CALL_LIFETIME = 120


def ordered(scopes: set[str] | list[str]) -> list[str]:
    """范围按 03 §2.5 枚举顺序排列(输出稳定,便于比对)。"""
    wanted = set(scopes)
    return [s for s in SCOPES if s in wanted]


def _common(stub: ZensStub, inst: Installation, sub: str) -> dict[str, Any]:
    return {
        "sub": sub,
        "tid": inst.tenant_id,
        "cid": inst.client_id,
        "ext": inst.key,
        "iid": inst.id,
    }


def sa_token(stub: ZensStub, inst: Installation, scopes: list[str]) -> tuple[str, dict[str, Any]]:
    now = stub.token_now()
    claims = tokens.base_claims(
        now,
        SA_LIFETIME,
        aud=["zens-api"],
        scope=" ".join(ordered(scopes)),
        **_common(stub, inst, inst.service_account_id),
    )
    claims = _reorder(claims, ("iss", "sub", "tid", "aud", "cid", "ext", "iid", "scope"))
    return tokens.sign("zens-sa+jwt", claims, stub.keyring.active(stub.now())), claims


def user_token(
    stub: ZensStub,
    inst: Installation,
    user: Member,
    pur: str,
    scopes: list[str],
    extra: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """代表用户访问令牌;`pur = sso` 寿命 300 秒,`tool` / `action` 120 秒(03 §2.2)。"""
    now = stub.token_now()
    lifetime = SSO_LIFETIME if pur == "sso" else CALL_LIFETIME
    tenant = stub.tenants[inst.tenant_id]
    claims = tokens.base_claims(
        now,
        lifetime,
        aud=["zens-api", inst.client_id],
        scope=" ".join(ordered(scopes)),
        **_common(stub, inst, user.id),
    )
    claims["pur"] = pur
    claims.update(extra or {})
    claims["av"] = tenant.authz_version  # 03 §2.2 规则 7:三处签发都带上
    return tokens.sign("zens-user+jwt", claims, stub.keyring.active(stub.now())), claims


def tool_scopes(inst: Installation) -> list[str]:
    """工具调用与动作执行的代表令牌范围 = 安装批准 ∩ 可进代表令牌的四项(03 §2.2 规则 4)。"""
    return ordered(set(inst.granted_scopes) & set(USER_SCOPES))


def id_token(stub: ZensStub, inst: Installation, user: Member, nonce: str) -> str:
    now = stub.token_now()
    tenant = stub.tenants[inst.tenant_id]
    claims = tokens.base_claims(
        now,
        SSO_LIFETIME,
        sub=user.id,
        tid=tenant.id,
        aud=inst.client_id,
        tenant_name=tenant.name,
        name=user.name,
        ext=inst.key,
        iid=inst.id,
    )
    claims["nonce"] = nonce
    # 主程序登录令牌签发时刻 = 其 exp 减 7 天(03 §6.3);桩没有登录令牌,取本次授权的时刻。
    claims["auth_time"] = claims["iat"]
    return tokens.sign("JWT", claims, stub.keyring.active(stub.now()))


def call_token(
    stub: ZensStub, inst: Installation, pur: str, extra: dict[str, Any] | None = None
) -> tuple[str, dict[str, Any]]:
    now = stub.token_now()
    claims = tokens.base_claims(
        now, CALL_LIFETIME, aud=[inst.client_id], **_common(stub, inst, inst.service_account_id)
    )
    claims = _reorder(claims, ("iss", "sub", "tid", "aud", "cid", "ext", "iid"))
    claims["pur"] = pur
    claims.update(extra or {})
    return tokens.sign("zens-call+jwt", claims, stub.keyring.active(stub.now())), claims


def _reorder(claims: dict[str, Any], first: tuple[str, ...]) -> dict[str, Any]:
    out = {k: claims[k] for k in first if k in claims}
    out.update({k: v for k, v in claims.items() if k not in out})
    return out
