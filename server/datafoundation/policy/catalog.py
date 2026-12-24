"""Feature presentation catalog in the same order as the existing feature keys."""

from datafoundation.tenancy.features import FEATURES

_DETAILS = (
    ("数据目录", "进入目录与搜索;数据集按 discover", "一"),
    ("SQL 控制台", "编写 SQL;数据按 query", "一"),
    ("数据源管理", "数据源、凭证、连通测试、元数据发现", "一"),
    ("数据集管理", "登记数据集、改列元数据、管理空间", "一"),
    ("动作管理", "定义、预演、停用动作", "一"),
    ("主数据同步", "同步映射增删改、启停、手动运行", "一"),
    ("授权与用户属性", "授权、功能点授予、用户属性定义与取值", "一"),
    ("审计与体检", "访问、操作审计及权限体检", "一"),
    ("数据基座设置", "租户限额、模型配置、留存期", "一"),
    ("同步与建模", "同步、模型、调度、数据质量", "二"),
    ("指标与语义", "语义模型、指标", "三"),
    ("新建面板", "新建面板", "三"),
    ("认证指标", "认证、撤销认证", "三"),
    ("智能问数", "数据基座页面智能问数", "三"),
    ("核验已验证问答", "审核、核验、停用已验证问答", "三"),
    ("数据服务接口", "发布接口、管理应用与凭证", "三"),
)


def permission_catalog() -> list[dict[str, str]]:
    return [
        dict(key=key, name=name, covers=covers, phase=phase)
        for key, (name, covers, phase) in zip(FEATURES, _DETAILS, strict=True)
    ]
