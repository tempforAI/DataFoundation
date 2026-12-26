"""Local deterministic sensitivity rules; sampled values never leave the classifier."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from datafoundation.ai.context import scrub_text

_SENSITIVE = ("public", "internal", "masked", "secret")
_CREDENTIAL = re.compile(
    r"password|passwd|pwd|secret|token|salt|authorization|api[_-]?key|private[_-]?key|密码|密钥",
    re.I,
)
_MONEY = re.compile(r"amount|price|cost|fee|金额|价格|单价|费用", re.I)
_CARD = re.compile(r"card|卡号|账号|account", re.I)
_ADDRESS = re.compile(r"address|addr|地址|住址", re.I)
_NUMBER = {
    "tinyint",
    "smallint",
    "integer",
    "bigint",
    "hugeint",
    "int",
    "float",
    "double",
    "double precision",
    "decimal",
    "numeric",
    "real",
}
_LABELS = {
    "id": "编号",
    "code": "编码",
    "name": "名称",
    "created_at": "创建时间",
    "updated_at": "更新时间",
    "phone": "手机号",
    "email": "邮箱",
    "amount": "金额",
    "address": "地址",
    "status": "状态",
    "region": "地区",
    "device": "设备",
    "device_id": "设备编号",
    "device_name": "设备名称",
    "device_code": "设备编码",
    "equipment": "设备",
    "equipment_id": "设备编号",
    "equipment_name": "设备名称",
    "asset": "资产",
    "asset_id": "资产编号",
    "asset_code": "资产编码",
    "asset_name": "资产名称",
    "material": "物料",
    "material_id": "物料编号",
    "material_code": "物料编码",
    "material_name": "物料名称",
    "part": "备件",
    "part_no": "备件编号",
    "part_name": "备件名称",
    "sku": "库存商品编码",
    "warehouse": "仓库",
    "warehouse_id": "仓库编号",
    "warehouse_code": "仓库编码",
    "inventory": "库存",
    "stock": "库存量",
    "quantity": "数量",
    "qty": "数量",
    "unit": "单位",
    "unit_price": "单价",
    "price": "价格",
    "cost": "成本",
    "fee": "费用",
    "total_amount": "总金额",
    "currency": "币种",
    "balance": "余额",
    "tax": "税额",
    "discount": "折扣",
    "order": "订单",
    "order_id": "订单编号",
    "order_no": "订单号",
    "order_date": "订单日期",
    "order_status": "订单状态",
    "customer": "客户",
    "customer_id": "客户编号",
    "customer_name": "客户名称",
    "supplier": "供应商",
    "supplier_id": "供应商编号",
    "supplier_name": "供应商名称",
    "vendor": "供应商",
    "employee": "员工",
    "employee_id": "员工编号",
    "employee_name": "员工姓名",
    "person_id": "人员编号",
    "user_id": "用户编号",
    "username": "用户名",
    "full_name": "姓名",
    "department": "部门",
    "department_id": "部门编号",
    "dept": "部门",
    "dept_id": "部门编号",
    "company": "公司",
    "company_id": "公司编号",
    "org": "机构",
    "org_id": "机构编号",
    "mobile": "手机号",
    "telephone": "联系电话",
    "email_address": "电子邮箱",
    "contact": "联系人",
    "contact_name": "联系人姓名",
    "contact_phone": "联系人电话",
    "id_card": "身份证号码",
    "bank_card": "银行卡号",
    "bank_account": "银行账号",
    "password": "密码",
    "pwd": "密码",
    "token": "令牌",
    "secret": "密钥",
    "api_key": "API 密钥",
    "description": "说明",
    "remark": "备注",
    "comment": "备注",
    "note": "备注",
    "label": "标签",
    "type": "类型",
    "category": "类别",
    "category_id": "类别编号",
    "level": "级别",
    "priority": "优先级",
    "active": "启用状态",
    "enabled": "启用状态",
    "deleted": "删除标记",
    "is_deleted": "删除标记",
    "created_by": "创建人",
    "updated_by": "更新人",
    "deleted_at": "删除时间",
    "timestamp": "时间戳",
    "date": "日期",
    "time": "时间",
    "start_time": "开始时间",
    "end_time": "结束时间",
    "start_date": "开始日期",
    "end_date": "结束日期",
    "due_date": "截止日期",
    "duration": "时长",
    "work_order": "工单",
    "work_order_id": "工单编号",
    "work_order_no": "工单号",
    "repair_order": "维修工单",
    "repair_date": "维修日期",
    "maintenance": "维保",
    "maintenance_type": "维保类型",
    "downtime": "停机时长",
    "downtime_hours": "停机小时数",
    "fault_code": "故障编码",
    "fault_name": "故障名称",
    "fault_type": "故障类型",
    "failure_reason": "故障原因",
    "failure_time": "故障时间",
    "repair_time": "维修时间",
    "production_line": "产线",
    "line_id": "产线编号",
    "line_name": "产线名称",
    "factory": "工厂",
    "factory_id": "工厂编号",
    "workshop": "车间",
    "workshop_id": "车间编号",
    "batch": "批次",
    "batch_id": "批次编号",
    "batch_no": "批次号",
    "lot_no": "批号",
    "serial_no": "序列号",
    "model": "型号",
    "specification": "规格",
    "spec": "规格",
    "location": "位置",
    "city": "城市",
    "country": "国家",
    "province": "省份",
    "district": "区县",
    "postal_code": "邮政编码",
    "zip_code": "邮政编码",
    "latitude": "纬度",
    "longitude": "经度",
    "count": "数量",
    "total": "合计",
    "rate": "比率",
    "percent": "百分比",
    "ratio": "比例",
    "min": "最小值",
    "max": "最大值",
    "average": "平均值",
    "avg": "平均值",
    "score": "得分",
    "rank": "排名",
    "version": "版本",
    "revision": "修订号",
    "source": "来源",
    "source_id": "来源编号",
    "target": "目标",
    "status_code": "状态码",
    "error_code": "错误码",
    "error_message": "错误信息",
    "result": "结果",
    "message": "消息",
    "reason": "原因",
    "zj": "主键",
    "bh": "编号",
    "bm": "编码",
    "mc": "名称",
    "cjsj": "创建时间",
    "gxsj": "更新时间",
    "sl": "数量",
    "je": "金额",
    "dj": "单价",
    "zt": "状态",
    "lx": "类型",
    "bz": "备注",
    "sbid": "设备编号",
    "sbmc": "设备名称",
    "wldm": "物料代码",
    "wlmc": "物料名称",
    "gdh": "工单号",
    "khmc": "客户名称",
    "gysmc": "供应商名称",
    "bmmc": "部门名称",
    "rybh": "人员编号",
    "sjh": "手机号",
    "yx": "邮箱",
    "dz": "地址",
    "sbbh": "设备编号",
    "cxbh": "产线编号",
}


@dataclass(frozen=True)
class Column:
    name: str
    physical_type: str
    comment: str = ""
    sensitivity: str = "internal"


@dataclass(frozen=True)
class Rule:
    semantic_type: str
    sensitivity: str
    label: str
    high_confidence: bool = False
    suspected_credential: bool = False


def _id_card(value: str) -> bool:
    if not re.fullmatch(r"[0-9]{17}[0-9Xx]", value):
        return False
    weight = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    return (
        "10X98765432"[sum(int(c) * w for c, w in zip(value[:17], weight, strict=True)) % 11]
        == value[-1].upper()
    )


def _luhn(value: str) -> bool:
    if not re.fullmatch(r"[0-9]{13,19}", value):
        return False
    digits = [int(v) * (2 if i % 2 else 1) for i, v in enumerate(value[::-1])]
    return sum(x - 9 if x > 9 else x for x in digits) % 10 == 0


def _raise(*values: str) -> str:
    return _SENSITIVE[max(_SENSITIVE.index(v) if v in _SENSITIVE else 3 for v in values)]


def classify(column: Column, samples: tuple[object, ...] = ()) -> Rule:
    name = column.name.casefold()
    hints = name + " " + column.comment.casefold()
    typ = column.physical_type.lower().split("(")[0].strip()
    label = scrub_text(_LABELS.get(name, column.name))[:30] or "字段"
    # Only local primitive values, bounded length; no samples are retained in
    # returned Rule or sent to a fake/provider.
    data = [str(v)[:512] for v in samples[:10000] if type(v) in (str, int, float, bool) and str(v)]
    n = len(data)

    def ratio(p: Any) -> float:
        return sum(bool(p(v)) for v in data) / n if n else 0

    if _CREDENTIAL.search(name):
        return Rule("text", "secret", label, True, True)
    if re.search(r"id[_-]?card|identity[_-]?number|身份证", name):
        return Rule("id_card", "secret", label, True)
    if re.search(r"bank[_-]?(?:card|account)|银行卡", name):
        return Rule("bank", "secret", label, True)
    if ratio(_id_card) >= 0.8:
        return Rule("id_card", "secret", label, True)
    if _CARD.search(hints) and ratio(_luhn) >= 0.95:
        return Rule("bank", "secret", label, True)
    if ratio(lambda v: re.fullmatch(r"1[3-9][0-9]{9}", v)) >= 0.8:
        return Rule("phone", _raise(column.sensitivity, "masked"), label, True)
    if ratio(lambda v: re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", v)) >= 0.8:
        return Rule("email", _raise(column.sensitivity, "masked"), label, True)
    if typ in _NUMBER and _MONEY.search(hints):
        return Rule("money", _raise(column.sensitivity, "internal"), label, True)
    if _ADDRESS.search(hints):
        return Rule("place", _raise(column.sensitivity, "internal"), label, True)
    if re.search(r"phone|mobile|telephone|手机|电话", name):
        return Rule("phone", _raise(column.sensitivity, "masked"), label)
    if re.search(r"email|邮箱", name):
        return Rule("email", _raise(column.sensitivity, "masked"), label)
    if typ in _NUMBER:
        kind = "quantity"
    elif typ.startswith(("timestamp", "date", "time")):
        kind = "time"
    elif typ in {"bool", "boolean"}:
        kind = "category"
    else:
        kind = "text"
    # Name-only indicators are conservative even when no local samples supplied.
    guessed = "masked" if re.search(r"phone|mobile|email|手机|邮箱", name) else "internal"
    return Rule(kind, _raise(column.sensitivity, guessed), label)


def merge(column: Column, rule: Rule, model: dict[str, Any]) -> Rule:
    """Rule-high-confidence types immutable, sensitivity only rises."""
    proposed = model.get("sensitivity")
    level = (
        _raise(rule.sensitivity, column.sensitivity, proposed)
        if proposed in _SENSITIVE
        else _raise(rule.sensitivity, column.sensitivity)
    )
    kind = rule.semantic_type
    candidate = model.get("semantic_type")
    typ = column.physical_type.lower().split("(")[0].strip()
    numeric = {"money", "quantity", "percent", "duration", "level"}
    textual = {
        "person",
        "org",
        "place",
        "code",
        "name",
        "phone",
        "email",
        "id_card",
        "bank",
        "text",
        "file",
        "category",
    }
    if not rule.high_confidence and isinstance(candidate, str):
        if candidate in numeric and typ in _NUMBER:
            kind = candidate
        elif candidate == "time" and typ.startswith(("date", "time", "timestamp")):
            kind = candidate
        elif (
            candidate in textual
            and typ not in _NUMBER
            and not typ.startswith(("date", "time", "timestamp"))
        ):
            kind = candidate
    if kind in {"id_card", "bank"}:
        level = "secret"
    elif kind in {"phone", "email"}:
        level = _raise(level, "masked")
    label = model.get("label")
    if (
        not isinstance(label, str)
        or not label.strip()
        or len(label) > 30
        or label.casefold() == column.name.casefold()
        or scrub_text(label) != label
    ):
        label = rule.label
    return Rule(kind, level, label, rule.high_confidence, rule.suspected_credential)


def catalog_candidate(dataset: str, columns: tuple[Column, ...]) -> dict[str, Any]:
    """Deterministic fake candidate: all data values excluded by interface."""
    label = _LABELS.get(dataset.casefold(), dataset)[:30]
    items = []
    for c in columns[:100]:
        rule = classify(c)
        items.append(
            {
                "name": c.name,
                "label": rule.label,
                "description": f"{rule.label}，{c.physical_type}"[:200],
                "semantic_type": rule.semantic_type,
                "sensitivity": rule.sensitivity,
            }
        )
    return {
        "dataset": dataset,
        "label": label,
        "description": f"{label}记录"[:200],
        "row_meaning": f"每行一条{label}记录"[:60],
        "columns": items,
    }


def merge_catalog(
    dataset: str, columns: tuple[Column, ...], rules: dict[str, Rule], model: dict[str, Any]
) -> tuple[dict[str, Any], ...]:
    """Trusted known column identities only; reject duplicate/unknown model names."""
    if model.get("dataset") != dataset:
        items = []
    else:
        items = model.get("columns", [])
    if not isinstance(items, list):
        items = []
    seen: dict[str, dict[str, Any]] = {}
    known = {c.name for c in columns}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        name = item["name"]
        if name not in known or name in seen:
            # Ambiguous output cannot replace any trusted deterministic rule.
            seen = {}
            break
        seen[name] = item
    output = []
    for column in columns:
        rule = rules.get(column.name) or classify(column)
        merged = merge(column, rule, seen.get(column.name, {}))
        output.append(
            {
                "name": column.name,
                "label": merged.label,
                "semantic_type": merged.semantic_type,
                "sensitivity": merged.sensitivity,
                "suspected_credential": merged.suspected_credential,
            }
        )
    return tuple(output)
