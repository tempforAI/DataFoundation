"""功能点目录与展开规则(07 §3.1–§3.3;05 `feature_grants` 的 CHECK 同一份清单)。"""

from __future__ import annotations

from collections.abc import Iterable

FEATURES: tuple[str, ...] = (
    "df.catalog.view",
    "df.sql.use",
    "df.source.manage",
    "df.dataset.manage",
    "df.action.manage",
    "df.master_sync.manage",
    "df.policy.manage",
    "df.audit.view",
    "df.settings.manage",
    "df.pipeline.manage",
    "df.metric.manage",
    "df.dashboard.create",
    "df.metric.certify",
    "df.ask.use",
    "df.ask.curate",
    "df.api.manage",
)
FEATURE_SET = frozenset(FEATURES)
# 07 §3.3 兼任规则:本租户没有任何角色被授予时,持 df.metric.manage 视同持有。
CONCURRENT = ("df.metric.certify", "df.ask.curate")
# 07 §3.2 初始引导:预置角色的种子功能点。
SEED_FEATURES: dict[str, tuple[str, ...]] = {
    "admin": FEATURES,
    "member": ("df.catalog.view",),
}


def expand_features(
    identity: str, granted: Iterable[str], tenant_granted: Iterable[str]
) -> frozenset[str]:
    """本人生效的功能点:所有者隐含全部;其余为角色授予之并,再按兼任规则补齐。"""
    if identity == "owner":
        return FEATURE_SET
    have = set(granted) & FEATURE_SET
    granted_anywhere = set(tenant_granted)
    if "df.metric.manage" in have:
        have |= {f for f in CONCURRENT if f not in granted_anywhere}
    return frozenset(have)
