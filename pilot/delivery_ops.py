"""Diagnose local data and manage a field ledger without providing production authorization."""

import argparse
import json
import sys

from pilot.delivery_ops_field import Invalid, export, field_init, field_status, record, review
from pilot.delivery_ops_probe import diagnose, verify

__all__ = ["diagnose", "export", "field_init", "field_status", "record", "review", "verify"]


def _choice(parser, field, yes, no, *, required=True):
    pair = parser.add_mutually_exclusive_group(required=required)
    pair.add_argument("--" + yes, dest=field, action="store_true")
    pair.add_argument("--" + no, dest=field, action="store_false")


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    probe = commands.add_parser("diagnose", help="只读检查本机目录，按需生成脱敏诊断包")
    for name in ("business", "hub", "node", "out"):
        probe.add_argument("--" + name)
    check = commands.add_parser("verify", help="以独立保管的 SHA-256 复验导出的文件")
    check.add_argument("--file", required=True)
    check.add_argument("--expect", required=True)
    home = argparse.ArgumentParser(add_help=False)
    home.add_argument("--home", required=True)
    new = commands.add_parser("init", parents=[home], help="新建验收目录，默认模拟演练")
    new.add_argument("--site", default="WH1")
    new.add_argument("--field", action="store_false", dest="simulated")
    commands.add_parser("status", parents=[home], help="复核当前证据摘要，查看逐项状态")
    rec = commands.add_parser("record", parents=[home], help="登记或重新测量，旧复核失效")
    rev = commands.add_parser("review", parents=[home], help="另一人复核当前记录")
    for group in (rec, rev):
        group.add_argument("--case", required=True)
    for key in ("operator", "evidence", "observation", "shift", "device", "target"):
        rec.add_argument("--" + key, required=True)
    rec.add_argument("--remedy", default="")
    _choice(rec, "passed", "pass", "fail")
    rev.add_argument("--reviewer", required=True)
    rev.add_argument("--note", required=True)
    rev.add_argument("--revision", required=True, type=int, help="待复核项目的 revision，变更后拒绝提交")
    _choice(rev, "approved", "approve", "reject")
    out = commands.add_parser("export", parents=[home], help="导出当前结果及历史，不复制证据原件")
    out.add_argument("--out", required=True)
    return parser


def main(argv=None):
    parser = _parser()
    args = vars(parser.parse_args(argv))
    command = args.pop("command")
    operations = dict(
        diagnose=diagnose,
        init=field_init,
        status=field_status,
        record=record,
        review=review,
        export=export,
        verify=verify,
    )
    try:
        if command == "diagnose" and not any(args[k] for k in ("business", "hub", "node")):
            raise Invalid("请至少选择一个待诊断目录")
        if command == "review":
            revision = args.pop("revision")
            rows = field_status(args["home"])["cases"]
            row = next((r for r in rows if r["id"] == args["case"]), None)
            if not row or row["revision"] != revision:
                raise Invalid("复核项已变化，请先查看当前记录")
            args["expected"] = row
        result = operations[command](**args)
    except Invalid as exc:
        print(json.dumps(dict(error=str(exc)), ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 3 if command == "diagnose" and not result["ok"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
