"""Local account policy. Keep authentication administration separate from the work floor."""

import json
import re
from datetime import datetime

from core.common import Problem, now, require, utc

PERMISSIONS = {
    "accounts": "账号与岗位授权管理",
    "shipping": "发货作业",
    "returns": "退货与验货",
    "service": "售后受理与补证",
    "risk": "风险复核",
    "originals": "按案读取原件",
    "appeal": "申诉材料与交付",
    "approve": "主管审批",
    "manage": "业务管理",
    "ops": "设备健康查看",
    "audit": "业务审计只读",
}
BUILTIN = {
    "ADMIN": ("账号安全管理员", ["accounts"]),
    "PACKER": ("打包员", ["shipping"]),
    "RECEIVER": ("收件员", ["returns"]),
    "SERVICE": ("售后专员", ["service"]),
    "RISK": ("风控复核员", ["risk"]),
    "APPEAL": ("申诉专员", ["appeal"]),
    "SUPERVISOR": ("仓库主管", ["manage", "approve", "ops", "audit"]),
    "OPS": ("设备运维", ["ops"]),
    "AUDITOR": ("审计员", ["audit"]),
    "ORIGINALS": ("原件读取附加授权", ["originals"]),
}
# Legacy lab names remain reserved even when their profiles aren't active in this process.
RESERVED = frozenset(
    "inspector evaluator reviewer reviewerb adapter adapterb picker pickerb appeal lead both receiver othertenant otherpicker lab-operator system device".split()
)


def fields(b, keys):
    require(isinstance(b, dict) and set(b) == set(keys.split()), 422, "FIELDS")


def username(value):
    require(
        isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{2,39}", value), 422, "USERNAME"
    )
    value = value.lower()
    require(value not in RESERVED, 422, "RESERVED_USERNAME")
    return value


def label(value, field="DISPLAY"):
    require(
        isinstance(value, str)
        and value.isprintable()
        and value.strip()
        and len(value) <= (200 if field == "REASON" else 64),
        422,
        field,
    )
    return value.strip()


def revision(b, current):
    n = b.get("revision")
    require(type(n) is int and n >= 0, 422, "FIELDS")
    require(n == current, 409, "STALE_REVISION")


def expiry(value, admin=False, current=None):
    if value is None:
        return None
    require(not admin and isinstance(value, str) and 0 < len(value) <= 40, 422, "EXPIRY")
    try:
        date = datetime.fromisoformat(value)
        # An administrator may disable or reassign an already expired account without renewing it.
        require(date.tzinfo and (date > now() or utc(date) == current), 422, "EXPIRY")
        return utc(date)
    except (ValueError, OverflowError) as exc:
        raise Problem(422, "EXPIRY") from exc


def unique(value, error):
    require(
        isinstance(value, list)
        and 1 <= len(value) <= 100
        and all(isinstance(k, str) and k.isascii() and len(k) <= 32 for k in value)
        and len(set(value)) == len(value),
        422,
        error,
    )
    return sorted(value)


def catalogue(db):
    return {
        r["id"]: dict(
            id=r["id"],
            display=r["display"],
            permissions=json.loads(r["permissions"]),
            revision=r["revision"],
            builtin=bool(r["builtin"]),
            assigned=r["assigned"],
        )
        for r in db.execute("""select r.*, (select count(*) from membership where role=r.id) assigned
                                from roles r order by builtin desc,id""")
    }


def role_permissions(roles, catalogue):
    require(all(r in catalogue for r in roles), 422, "ROLE_NOT_FOUND")
    permissions = {p for r in roles for p in catalogue[r]["permissions"]}
    require(permissions and permissions <= PERMISSIONS.keys(), 422, "INVALID_PERMISSION")
    require("accounts" not in permissions or roles == ["ADMIN"], 422, "ADMIN_EXCLUSIVE")
    require(
        "originals" not in permissions or permissions.intersection({"service", "risk"}),
        422,
        "ORIGINALS_REQUIRE_REVIEW",
    )
    return sorted(permissions)


def assigned(db, user):
    return [r[0] for r in db.execute("select role from membership where username=? order by role", (user,))]


def invalidate(db, user):
    db.execute("update accounts set revision=revision+1 where username=?", (user,))
    db.execute("delete from sessions where username=?", (user,))


def log(db, actor, action, target, reason="", detail=""):
    db.execute(
        "insert into audit(at,actor,action,target,reason,detail) values(?,?,?,?,?,?)",
        (utc(now()), actor, action, target, reason, detail),
    )


def change_role(db, actor, op, b):
    delete = op == "role_delete"
    fields(b, "id revision reason" if delete else "id display permissions revision reason")
    require(type(b["revision"]) is int and b["revision"] >= 0, 422, "FIELDS")
    rid = b["id"]
    require(isinstance(rid, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{2,31}", rid), 422, "ROLE_ID")
    reason = label(b["reason"], "REASON")
    roles = catalogue(db)
    old = roles.get(rid)
    require(not old or not old["builtin"], 403, "BUILTIN_ROLE")
    if delete:
        require(old, 404, "ROLE_NOT_FOUND")
        revision(b, old["revision"])
        require(not old["assigned"], 409, "ROLE_IN_USE")
        # A form left open across a delete/recreate must not mutate the new role.
        db.execute("insert or replace into retired_roles values(?,?)", (rid, old["revision"]))
        db.execute("delete from roles where id=?", (rid,))
        log(db, actor, op, rid, reason, detail="、".join(old["permissions"]))
        return {"ok": True}
    title = label(b["display"])
    grants = unique(b["permissions"], "PERMISSION_REQUIRED")
    require(all(p in PERMISSIONS for p in grants), 422, "INVALID_PERMISSION")
    require("accounts" not in grants, 403, "ADMIN_PERMISSION_RESERVED")
    if old:
        require(b["revision"] != 0, 409, "ROLE_EXISTS")
        revision(b, old["revision"])
        roles[rid] = {**old, "permissions": grants}
        # Validate the entire resulting grant set before writing a single change.
        affected = [r[0] for r in db.execute("select username from membership where role=?", (rid,))]
        for user in affected:
            role_permissions(assigned(db, user), roles)
        db.execute(
            "update roles set display=?, permissions=?, revision=revision+1 where id=?",
            (title, json.dumps(grants), rid),
        )
        for user in affected:
            invalidate(db, user)
        detail = "、".join(old["permissions"]) + " → " + "、".join(grants) + f"　影响 {len(affected)} 人"
    else:
        require(b["revision"] == 0, 404, "ROLE_NOT_FOUND")
        prior = db.execute("select revision from retired_roles where id=?", (rid,)).fetchone()
        db.execute(
            "insert into roles values(?,?,?,0,?)",
            (rid, title, json.dumps(grants), prior[0] + 1 if prior else 1),
        )
        detail = "、".join(grants)
    log(db, actor, op, rid, reason, detail)
    return catalogue(db)[rid]
