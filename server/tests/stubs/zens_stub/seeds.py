"""缺省装载数据:《07》附录 A.1 的主体与工单,加两租户(17 §5.1「缺省装载」、§6「双租户」)。

`eval` 档的主程序侧数据(设备、工单等记录)由数据生成器 `--load stub` 产出装载块,经 `/_stub/load`
(`replace: false` + `extend`)追加到租户 T1、T2 上,不在这里写死(17 §6)。
编号一律 `stable_id(...)` 生成:同名同 id,用例里用 `ids()` 取。
"""

from __future__ import annotations

from typing import Any

from tests.stubs.zens_stub.state import empty_doc, stable_id


def ids() -> dict[str, str]:
    """用例与夹具引用的编号:租户 T1、T2,成员 U、U2、U3、A、T2_U,工单 R1–R3,部门。"""
    out = {"T1": stable_id("tenant", "T1"), "T2": stable_id("tenant", "T2")}
    for name in ("U", "U2", "U3", "A"):
        out[name] = stable_id("T1", "member", name)
    out["T2_U"] = stable_id("T2", "member", "U")
    for name in ("R1", "R2", "R3"):
        out[name] = stable_id("T1", "work_order", name)
    for name in ("D_EAST", "D_EAST_SH", "D_EAST_HZ", "D_NORTH"):
        out[name] = stable_id("T1", "dept", name)
    out["T2_D"] = stable_id("T2", "dept", "D_MAIN")
    return out


ROLES = [
    {
        "key": "admin",
        "name": "管理员",
        "builtin": "admin",
        "description": "预置管理员",
        "features": [],
    },
    {
        "key": "member",
        "name": "成员",
        "builtin": "member",
        "description": "预置成员",
        "features": [],
    },
    {"key": "sales", "name": "销售", "builtin": None, "description": "", "features": []},
]

# 设备维修行业包对应的主程序侧对象(《10》§5.1:设备、备件、供应商、部门四个对象 + 工单)
MAINTENANCE_OBJECTS: dict[str, dict[str, Any]] = {
    "equipment": {
        "properties": ["code", "name", "line", "category", "status_text", "department_code"],
        "identity": ["code"],
        "unique": ["code"],
        "title_property": "name",
    },
    "spare_part": {
        "properties": ["part_no", "name", "category", "unit_price"],
        "identity": ["part_no"],
        "unique": ["part_no"],
    },
    "supplier": {
        "properties": ["supplier_code", "name", "city"],
        "identity": ["supplier_code"],
        "unique": ["supplier_code"],
    },
    "department": {
        "properties": ["dept_code", "name", "parent_code"],
        "identity": ["dept_code"],
        "unique": ["dept_code"],
    },
}


def _doc(objects: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """本体文档的最小形状(README「装载格式 · 本体」【假设】键名)。"""
    doc = empty_doc()
    doc["object_types"] = [
        {"key": key, "name": key, "properties": [{"key": p, "name": p} for p in spec["properties"]]}
        for key, spec in objects.items()
    ]
    return doc


def default_seed() -> dict[str, Any]:
    i = ids()
    t1_objects: dict[str, Any] = {
        "work_order": {
            "properties": ["title", "status", "dept_id"],
            "title_property": "title",
        },
        **MAINTENANCE_OBJECTS,
    }
    work_orders = [
        ("R1", "泵坏了", "open", "D_EAST"),
        ("R2", "阀门", "done", "D_EAST"),
        ("R3", "电机", "open", "D_NORTH"),
    ]
    t1 = {
        "id": i["T1"],
        "name": "测试租户一",
        "departments": [
            {"id": i["D_EAST"], "parent_id": None, "name": "华东大区", "code": "D_EAST", "sort": 0},
            {
                "id": i["D_EAST_SH"],
                "parent_id": i["D_EAST"],
                "name": "上海",
                "code": "D_EAST_SH",
                "sort": 0,
            },
            {
                "id": i["D_EAST_HZ"],
                "parent_id": i["D_EAST"],
                "name": "杭州",
                "code": "D_EAST_HZ",
                "sort": 1,
            },
            {
                "id": i["D_NORTH"],
                "parent_id": None,
                "name": "华北大区",
                "code": "D_NORTH",
                "sort": 1,
            },
        ],
        "roles": ROLES,
        "ontology_manage_roles": ["admin"],
        "members": [
            {
                "id": i["U"],
                "name": "成员 U",
                "email": "u@example.com",
                "department_id": i["D_EAST"],
                "roles": ["member", "sales"],
            },
            {
                "id": i["U2"],
                "name": "成员 U2",
                "email": "u2@example.com",
                "department_id": i["D_NORTH"],
                "roles": ["member", "sales"],
            },
            {
                "id": i["U3"],
                "name": "成员 U3",
                "email": "u3@example.com",
                "department_id": i["D_EAST"],
                "roles": ["member", "sales"],
            },
            {
                "id": i["A"],
                "name": "管理员 A",
                "email": "a@example.com",
                "identity": "admin",
                "department_id": i["D_EAST"],
                "roles": ["admin"],
            },
        ],
        "ontology": {"seq": 1, "at": "2026-12-01T00:00:00Z", "doc": _doc(t1_objects)},
        "objects": t1_objects,
        "records": {
            "work_order": [
                {
                    "id": i[rid],
                    "data": {"title": title, "status": status, "dept_id": dept},
                    "created_by": i["A"],
                    "created_at": f"2026-11-0{n + 1}T02:00:00Z",
                }
                for n, (rid, title, status, dept) in enumerate(work_orders)
            ]
        },
        # 主程序里可见的工单:U = {R1, R2}(07 附录 A.1);U3 同 U;U2 = {R3};A 管理员不受限
        "visibility": {
            i["U"]: {"work_order": {"ids": [i["R1"], i["R2"]]}},
            i["U3"]: {"work_order": {"ids": [i["R1"], i["R2"]]}},
            i["U2"]: {"work_order": {"ids": [i["R3"]]}},
            i["A"]: {key: {"unrestricted": True} for key in t1_objects},
            "*": {key: {"unrestricted": True} for key in MAINTENANCE_OBJECTS},
        },
        "service_perms": {key: {} for key in t1_objects},
    }
    t2 = {
        "id": i["T2"],
        "name": "测试租户二",
        "departments": [
            {"id": i["T2_D"], "parent_id": None, "name": "总部", "code": "D_MAIN", "sort": 0}
        ],
        "roles": ROLES,
        "members": [
            {
                "id": i["T2_U"],
                "name": "租户二成员",
                "email": "t2u@example.com",
                "department_id": i["T2_D"],
                "roles": ["member"],
            },
        ],
        "ontology": {"seq": 1, "at": "2026-12-01T00:00:00Z", "doc": _doc(MAINTENANCE_OBJECTS)},
        "objects": MAINTENANCE_OBJECTS,
        "visibility": {"*": {key: {"unrestricted": True} for key in MAINTENANCE_OBJECTS}},
        "service_perms": {key: {} for key in MAINTENANCE_OBJECTS},
    }
    return {"tenants": [t1, t2], "current_user": {"tenant_id": i["T1"], "user_id": i["U"]}}
