"""离线核对手册的 OpenAPI、样例、反例、签名和两条审计事件。依赖见 requirements.lock。"""

import base64
import hashlib
import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from jsonschema import Draft202012Validator, FormatChecker
from openapi_spec_validator import validate

ROOT = Path(__file__).resolve().parent


def no_duplicates(items):
    d = {}
    for k, v in items:
        if k in d:
            raise ValueError("重复 JSON 属性 " + k)
        d[k] = v
    return d


def read(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"), object_pairs_hook=no_duplicates)


def require(condition, note):
    if not condition:
        raise ValueError(note)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canon(data):
    return rfc8785.dumps(data)


def hash_obj(data):
    return digest(canon(data))


def decode(s):
    return base64.b64decode(s, validate=True)


spec = json.loads((ROOT.parents[1] / "contracts/core.json").read_text("utf8"))
example = read("02-订单联调样例.json")
counter = read("09-反例与待认领样例.json")
trust = read("08-测试公钥.json")
pk = Ed25519PublicKey.from_public_bytes(decode(trust["public_key_b64"]))


def failures(rule, payload):
    root = {"components": spec["components"], "allOf": [rule]}
    return list(Draft202012Validator(root, format_checker=FormatChecker()).iter_errors(payload))


def check(rule, payload, name):
    errs = failures(rule, payload)
    if errs:
        raise ValueError(name + " 结构错误 " + str(list(errs[0].path)) + " " + errs[0].message)


def named(name):
    return {"$ref": "#/components/schemas/" + name}


def semantic(name, d):
    # 独立放在服务层的跨字段规则。这里只实现附件例子覆盖的子集。
    if name == "RegisterEvidence":
        if hash_obj(d["manifest"]) != d["manifest_sha256"]:
            return "MANIFEST_MISMATCH"
        return semantic("Manifest", d["manifest"])
    if name == "Manifest":
        ids = [a["asset_id"] for a in d["assets"]]
        if len(set(ids)) != len(ids):
            return "ASSET_ID_CONFLICT"
        seq = [a["seq"] for a in d["assets"]]
        if seq != sorted(set(seq)):
            return "ASSET_SEQUENCE"
        return semantic("Weight", d["weight"])
    if name == "Weight":
        vals = [d[k] for k in ("gross_weight_g", "packaging_g", "ice_g", "other_tare_g", "net_weight_g")]
        if any(Decimal(str(v)) * 1000 % 1 for v in vals if v is not None):
            return "WEIGHT_PRECISION"
        if all(v is not None for v in vals):
            g, p, i, o, n = [int(Decimal(str(v)) * 1000) for v in vals]
            if n != g - p - i - o:
                return "WEIGHT_MISMATCH"
        pts = d["weighing_trace_json"]
        for a, b in zip(pts, pts[1:], strict=False):
            if b["seq"] <= a["seq"] or b["mono_ms"] < a["mono_ms"]:
                return "MONO_ORDER"
        if d["lock_seq"] is not None:
            locks = [p for p in pts if p["seq"] == d["lock_seq"] and p["stable"]]
            if len(locks) != 1:
                return "MISSING_LOCK"
    if name == "Defect":
        x1, y1, x2, y2 = d["bbox"]
        if x2 <= x1 or y2 <= y1:
            return "BBOX_EMPTY"
    if name == "FinishUpload":
        if [z["number"] for z in d["parts"]] != list(range(1, len(d["parts"]) + 1)):
            return "PART_SEQUENCE"
    return None


def check_receipt(result, reg):
    rec = result["receipt"]
    body = rec["body"]
    require(body["key_id"] == trust["key_id"], "未知密钥")
    pk.verify(decode(rec["signature_b64"]), canon(body))
    require(
        body["evidence_id"] == reg["manifest"]["evidence_id"] == result["evidence_id"], "回执不属于本证据"
    )
    require(
        body["manifest_sha256"] == result["manifest_sha256"] == hash_obj(reg["manifest"]), "清单摘要不一致"
    )
    require(body["manifest_version"] == reg["manifest"]["manifest_version"], "清单版本错误")

    def fields(z):
        return (z["asset_id"], z["sha256"], z["bytes"])

    require(
        [fields(z) for z in body["objects"]] == [fields(z) for z in reg["manifest"]["assets"]],
        "对象集合错误",
    )
    changed = deepcopy(body)
    changed["objects"][0]["bytes"] += 1
    try:
        pk.verify(decode(rec["signature_b64"]), canon(changed))
    except InvalidSignature:
        return
    raise ValueError("测试变更未被识别")


def run():
    validate(spec)
    ops = {
        op["operationId"]: (path, m, op)
        for path, methods in spec["paths"].items()
        for m, op in methods.items()
    }
    require(len(ops) == sum(len(v) for v in spec["paths"].values()), "operationId 重复")
    for sch in spec["components"]["schemas"].values():
        Draft202012Validator.check_schema(sch)
    print("OpenAPI 通过，操作", len(ops), "数据结构", len(spec["components"]["schemas"]))
    regs = {}
    receipts = 0
    checked = 0
    case_version = 0
    audit = 0
    expected_eval = None
    seen_keys = set()
    attempts = {}
    evidence_ids = set()
    for step, x in enumerate(example["exchanges"], 1):
        require(x["step"] == step, "步骤号不连续")
        name = x["operationId"]
        pattern, method, op = ops[name]
        path = x["path"]
        target = None
        if "{id}" in pattern:
            target = path.split("/")[pattern.split("/").index("{id}")]
            pattern = pattern.replace("{id}", target)
        require(pattern == path and method.upper() == x["method"], "路径或方法不一致")
        for param in op.get("parameters", []):
            if param.get("required"):
                value = target if param["in"] == "path" else x["headers"][param["name"]]
                check(param["schema"], value, param["name"])
        req = x.get("body", {})
        result = x["response"]
        if method == "post":
            idk = x["headers"]["Idempotency-Key"]
            require(idk not in seen_keys, "此顺序样例包含重复请求键")
            seen_keys.add(idk)
            rule = op["requestBody"]["content"]["application/json"]["schema"]
            check(rule, req, name)
            require(semantic(rule["$ref"].split("/")[-1], req) is None, "请求组合语义错误 " + name)
        check(
            op["responses"][str(x["expected_http"])]["content"]["application/json"]["schema"], result, name
        )
        if name == "registerEvidence":
            m = req["manifest"]
            reg_id = m["evidence_id"]
            regs[reg_id] = req
            require(m["config_sha256"] == hash_obj(example["config"]), "配置摘要不符")
            raw = canon(m["weight"]["weighing_trace_json"])
            require(len(m["assets"]) == 1 and m["assets"][0]["role"] == "TRACE", "示例应仅含轨迹")
            require(
                (len(raw), digest(raw)) == (m["assets"][0]["bytes"], m["assets"][0]["sha256"]),
                "轨迹原始字节不符",
            )
        if name == "startUpload":
            require(
                req["evidence_id"] in regs
                and req["asset_id"] == regs[req["evidence_id"]]["manifest"]["assets"][0]["asset_id"],
                "上传素材与登记不符",
            )
            attempts[result["upload_id"]] = req
        if name in ("authorizePart", "finishUpload", "readUpload"):
            a = attempts[target]
            asset = regs[a["evidence_id"]]["manifest"]["assets"][0]
            if name == "authorizePart":
                require(
                    req["bytes"] == asset["bytes"] and req["sha256"] == asset["sha256"], "分片与对象不符"
                )
            if name == "finishUpload":
                require(
                    req["manifest_sha256"] == a["manifest_sha256"]
                    and req["parts"][0]["bytes"] == asset["bytes"]
                    and req["parts"][0]["sha256"] == asset["sha256"],
                    "提交清单与文件不符",
                )
        if name == "getEvidence":
            require(
                result["integrity"] == "VERIFIED" and result["completeness"] == "PARTIAL",
                "示例应为已签收且缺件",
            )
            check_receipt(result, regs[target])
            receipts += 1
            evidence_ids.add(target)
        if name == "openReturn":
            case_version = result["version"]
            case_id = result["return_id"]
        if name in ("receiveReturn", "submitInspection", "reviewCase", "requestExport"):
            require(
                (target or req.get("return_id")) == case_id and req["case_version"] == case_version,
                "案件目标或版本跳跃",
            )
            if name != "requestExport":
                next_version = result.get("case_version", result.get("version"))
                require(next_version == case_version + 1, "版本没有逐次递增")
                case_version = next_version
        if name == "receiveReturn":
            intake = result["intake_id"]
            evid = req["evidence_id"]
            require(
                evid in evidence_ids
                and regs[evid]["manifest"]["local_ticket_id"] == req["local_ticket_id"],
                "实物交接错误",
            )
        if name == "submitInspection":
            require(req["intake_id"] == intake and req["evidence_id"] == evid, "拆箱未引用本次交接")
            require(
                req["weight_version"] == regs[evid]["manifest"]["weight"]["weight_version"], "称量版本错误"
            )
            require(
                set(req["asset_ids"]) <= {a["asset_id"] for a in regs[evid]["manifest"]["assets"]},
                "拆箱引用了非本次交接素材",
            )
        if name == "getReturn":
            ev = result["latest_eval"]
            expected_eval = ev["eval_id"]
            require(ev["input_sha256"] == hash_obj(example["input_snapshot"]), "评估快照与摘要不符")
            require(
                result["version"] == case_version
                and not ev["is_shadow_mode"]
                and ev["decision"] == "MANUAL_REVIEW",
                "缺件应人工复核",
            )
        if name == "reviewCase":
            require(req["eval_id"] == expected_eval, "评估版本错误")
        if name == "getExport":
            require(result["status"] == "PREVIEW_ONLY", "示例不能正式导出")
        checked += 1
    prev = "0" * 64
    for no, item in enumerate(example["audit_chain"], 1):
        check(named("AuditLog"), item, "审计")
        copy = dict(item)
        stored = copy.pop("row_hash")
        link = copy.pop("prev_hash")
        require(str(no) == item["chain_seq"] and prev == link, "链序或前摘要不符")
        prev = digest(b"agri.audit.v1" + bytes.fromhex(link) + canon(copy))
        require(prev == stored, "审计链不符")
        audit += 1
    for b in counter["bad"]:
        body = b["payload"]
        typ = b["schema"]
        layer = "schema" if failures(named(typ), body) else "domain"
        err = "SCHEMA" if layer == "schema" else semantic(typ, body)
        require((layer, err) == (b["expected_layer"], b["error"]), "反例检查不符 " + b["test"])
    orphan = counter["unclaimed"]
    check(named("RegisterEvidence"), orphan, "无号暂存")
    require(semantic("RegisterEvidence", orphan) is None and orphan["order_id"] is None, "无号正例错误")
    print(
        "顺序样例",
        checked,
        "次交换，案件版本",
        case_version,
        "合成签名与变更检查",
        receipts,
        "审计行",
        audit,
    )
    print("应拒绝的反例", len(counter["bad"]), "项按预定层拦截，另通过待认领正例。此脚本未发起网络请求。")


if __name__ == "__main__":
    run()
