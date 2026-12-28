"""Native first-run setup and maintenance console for the offline distribution."""

import argparse
import json
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox

from pilot.delivery_wizard_field import FieldWindow, stamp
from pilot.delivery_wizard_ui import AMBER, EDGE, INK, MINT, PAPER, RED, SUB, TEAL, problem

HOSTED_URL = "https://api.hazelsight.work/"
ROLES = {
    "desk": ("单机工作台", "在这台电脑办理业务，首次启动时创建账号。", "启动工作台"),
    "hub": ("中央机", "管理联网工位、集中调度、签收和备份。", "启动中央服务"),
    "node": ("联网工位", "使用中央机签发的配对文件，接收任务并同步。", "启动联网工位"),
}
RESULTS = {"PASS": ("通过", TEAL), "WARN": ("提醒", AMBER), "FAIL": ("异常", RED), "SKIP": ("跳过", SUB)}


def options(role, host, port, bundle):
    values = {"role": role}
    if role == "hub":
        if not host.strip():
            raise ValueError("请填写中央机的固定私网地址。单机演练可用 127.0.0.1。")
        if not port.isascii() or not port.isdigit() or len(port) > 5 or not 1024 <= int(port) <= 65535:
            raise ValueError("端口应为 1024 到 65535 之间的整数。")
        values.update(host=host.strip(), port=int(port))
    elif role == "node":
        if not bundle.strip():
            raise ValueError("请先选择中央机签发的工位配对文件。")
        values["bundle"] = bundle.strip()
    elif role != "desk":
        raise ValueError("请重新选择设备用途。")
    return values


class Wizard(FieldWindow):
    def __init__(self, root, api, ops):
        super().__init__(root, api, ops)
        self.saved = {}
        self.role = "desk"
        self.settings = {"host": "127.0.0.1", "port": "8743", "bundle": ""}
        self.build = {}
        self.trusted = False
        for key, label, action in (
            ("start", "首次部署", self.start),
            ("health", "运维诊断", self.diagnostics),
            ("field", "现场验收", self.field),
            ("version", "版本与回退", self.versions),
        ):
            self.button(self.rail, label, action, key, type_="nav")
        self.start()

    def start(self):
        try:
            self.build = self.api.version()
            self.version_text.configure(text="版本  " + self.build["current"])
            self.saved = self.api.profile() or {}
            self.pending: dict = {} if self.saved else getattr(self.api, "pending_setup", dict)()
            if self.pending:
                self.role = self.pending["role"]
                if self.role == "hub":
                    self.settings.update(host=self.pending["host"], port=self.pending["port"])
                    self.vars.clear()
            self.trusted = True
        except Exception as e:
            self.trusted = False
            self.saved = {}
            self.page(
                "start",
                "暂时无法读取部署信息",
                "为保护已有资料，当前禁止重复初始化。请检查安装位置、账户及数据目录权限。",
            )
            self.notice(problem(e), True)
            row = self.row(top=18)
            self.button(row, "重新读取", self.start, "retry", type_="primary")
            self.button(row, "查看诊断", self.diagnostics, "diagnose")
            return
        if self.saved:
            self.role = self.saved["role"]
            self.nav["start"].configure(text="运行中心")
            self.ready()
        else:
            self.nav["start"].configure(text="首次部署")
            self.pick_role(self.role)

    def pick_role(self, role):
        if self.saved or not self.trusted:
            return
        for key in self.settings:
            if key in self.vars:
                self.settings[key] = self.vars[key].get()
        self.role = role
        self.page(
            "start",
            "选择本机用途",
            "第 1 步，共 3 步　　选择用途    /    检查环境    /    确认部署",
            "检测到未完成的部署。请继续原用途，保留原目录。"
            if self.pending
            else "检查不会创建业务数据。开始部署后请沿用原用途和目录。",
        )
        for key, (title, hint, _) in ROLES.items():
            if self.pending and key != self.pending["role"]:
                continue
            active = key == role
            box = self.panel(bg=MINT if active else PAPER, border=TEAL if active else EDGE, pad=13)
            self.button(
                box,
                "已选用" if active else "选用",
                lambda k=key: self.pick_role(k),
                "role_" + key,
                type_="primary" if active else "plain",
                side="right",
            )
            left = tk.Frame(box, bg=box["bg"])
            left.pack(side="left", fill="x", expand=True)
            self.note(left, title, TEAL if active else INK, size=16, bold=True, top=0)
            self.note(left, hint, top=4)
        if role == "hub":
            box = self.panel(pad=12)
            self.note(box, "跨机联网请填写本机固定私网地址。127.0.0.1 只允许本机连接。", AMBER, top=0)
            self.input(box, "host", "中央机 IPv4 地址", self.settings["host"])
            self.input(box, "port", "监听端口", self.settings["port"])
        elif role == "node" and self.pending.get("bound"):
            self.note(
                self.panel(pad=12),
                f"已登记工位 {self.pending['station']}。请继续完成本机配置，无需再次配对。",
                AMBER,
                top=0,
            )
        elif role == "node":
            box = self.panel(pad=12)
            self.input(
                box,
                "bundle",
                "一次性配对文件",
                self.settings["bundle"],
                lambda: filedialog.askopenfilename(parent=self.tk, title="选择由中央机签发的配对文件"),
            )
            self.note(box, "请核对文件来自可信中央机，勿通过公共群聊转发。", AMBER)
        row = self.row(top=18)
        self.button(row, "检查环境   →", self.check, "check", type_="primary")
        self.remote(row)

    def remote(self, row):
        self.button(row, "打开云端工作台", self.open_remote, "remote")
        self.note(self.row(top=8), "仅需远程办公可直接登录云端。云端与本机分开保存账号和数据，不会自动上传本机资料。")

    def open_remote(self):
        try:
            if not webbrowser.open_new_tab(HOSTED_URL):
                raise OSError()
        except (OSError, webbrowser.Error):
            self.notice("未能启动默认浏览器，请手动访问 " + HOSTED_URL, True)

    def check(self):
        if not self.trusted:
            self.start()
            return
        if self.saved:
            cfg = self.saved
            args = {"role": cfg["role"], "host": cfg["host"] or "127.0.0.1", "port": cfg["port"] or 8743}
        else:
            for key, var in self.vars.items():
                if key in self.settings:
                    self.settings[key] = var.get().strip()
            try:
                args = (
                    {"role": "node", "bundle": ""}
                    if self.pending.get("bound")
                    else options(self.role, **self.settings)
                )
            except ValueError as e:
                self.notice(problem(e), True)
                return
        self.run(
            "正在检查本机环境，请稍候…",
            lambda: self.api.check(**args),
            lambda result: self.show_check(result, args),
        )

    def show_check(self, result, args):
        ok = (
            result["ok"]
            and bool(result["checks"])
            and not any(c["status"] == "FAIL" for c in result["checks"])
        )
        self.page(
            "start",
            "环境满足部署要求" if ok else "请先处理异常",
            ("本机环境复查" if self.saved else "第 2 步，共 3 步　　检查环境")
            + "     /     "
            + ROLES[self.role][0],
        )
        row = self.row(top=16)
        if ok and not self.saved:
            self.button(row, "核对部署信息   →", lambda: self.confirm(args), "confirm", type_="primary")
        self.button(
            row,
            "重新检查",
            lambda: self.run(
                "重新检查中…", lambda: self.api.check(**args), lambda result: self.show_check(result, args)
            ),
            "retry",
        )
        self.button(row, "返回", self.start, "back")
        self.checks(result)

    def checks(self, result):
        box = self.panel(top=17, pad=12)
        for i, item in enumerate(result["checks"]):
            if i:
                self.row(box, top=9, bg=EDGE).configure(height=1)
            line = self.row(box, top=9 if i else 0)
            label, color = RESULTS[item["status"]]
            self.label(line, label, 13, color, True).pack(side="right")
            self.wrap(self.label(line, item["label"], 15, INK, True)).pack(
                side="left", expand=True, fill="x"
            )
            self.note(box, item["detail"], color if color in (RED, AMBER) else SUB, top=3)

    def confirm(self, args):
        self.page(
            "start", "核对部署信息", "第 3 步，共 3 步　　确认后将保存本机用途。请先核对设备和安装位置。"
        )
        box = self.panel(top=18)
        self.note(box, ROLES[self.role][0], TEAL, bold=True, size=18, top=0)
        self.note(box, "安装位置　" + self.build["root"])
        if self.role == "hub":
            self.note(box, f"服务地址　{args['host']}:{args['port']}")
            self.note(
                box,
                "将初始化中央库，配置本机备份并创建首份副本。跨机部署还需单独设置防火墙和异机保管。",
                AMBER,
                top=12,
            )
        elif self.role == "node" and self.pending.get("bound"):
            self.note(box, "沿用已登记工位　" + self.pending["station"])
        elif self.role == "node":
            self.note(box, "配对文件　" + args["bundle"])
            self.note(box, "请先启动中央服务。配对成功后请妥善处理一次性文件。", AMBER, top=12)
        else:
            self.note(box, "工作台使用当前 Windows 账户的本地业务目录。已有账号请继续使用原凭据。", top=12)
        row = self.row(top=17)
        self.button(
            row,
            "确认部署",
            lambda: self.run("正在部署，请保持此窗口打开…", lambda: self.api.deploy(**args), self.deployed),
            "deploy",
            type_="primary",
        )
        self.button(row, "返回修改", self.start, "back")

    def deployed(self, result):
        self.saved = result
        self.settings["bundle"] = ""
        self.nav["start"].configure(text="运行中心")
        self.ready()
        self.notice("部署已完成。现在可以按下方说明启动。")

    def ready(self):
        cfg = self.saved
        role = cfg["role"]
        label, _, launch = ROLES[role]
        self.page("start", label, "本机已经完成部署。启动前请确认当前没有重复运行的实例。")
        box = self.panel(top=18)
        steps = {
            "desk": "保持启动窗口开启。首次使用请从启动窗口读取初始化码，在浏览器创建安全管理员。",
            "hub": "先启动中央服务，等待监听成功后再打开主管工作台。已安装常驻服务时，请勿重复启动。",
            "node": "先确认中央服务可用，再启动本工位。保持工位窗口开启并核对心跳状态。",
        }
        self.note(box, steps[role], INK, top=0)
        row = self.row(box, top=14)
        self.button(row, launch, lambda: self.launch(False), "launch", type_="primary")
        if role == "hub":
            self.button(row, "打开主管工作台", lambda: self.launch(True), "supervisor")
        if role == "node":
            self.button(row, "打开岗位工作台", lambda: self.launch(True), "station_desk")
        self.remote(row)
        box = self.panel()
        self.note(box, "本机配置", INK, size=17, bold=True, top=0)
        for key, name in (("business", "业务目录"), ("hub", "中央目录"), ("node", "工位目录")):
            if cfg[key]:
                self.note(box, name + "　" + cfg[key], top=9)
        if cfg["host"]:
            self.note(box, f"中央地址　{cfg['host']}:{cfg['port']}")
        self.note(box, "安装版本　" + self.build["current"])
        if role == "hub":
            self.note(
                box, "同机备份无法抵御整机丢失。请将完整备份、清单和恢复密钥分别异机保管。", AMBER, top=12
            )
        row = self.row(top=16)
        self.button(row, "复查环境", self.check, "check")
        self.button(row, "运维诊断", self.diagnostics, "diagnose")
        if role == "hub":
            self.button(row, "生成工位配对文件", self.issue_page, "invite")

    def issue_page(self):
        self.page(
            "start",
            "生成一次性配对文件",
            "请核对工位。重新签发会使该工位此前未用的邀请失效，已登记的设备不会被替换。",
        )
        panel = self.panel()
        self.choice(panel, "station", [(s, s) for s in ("ST-03", "ST-04", "RC-02", "RC-03")], "ST-03")
        self.note(panel, "ST 为发货工位，RC 为退货工位。配对文件含一次性凭据，仅交给对应设备。", AMBER)
        row = self.row(top=16)
        self.button(row, "选择保存位置", self.issue, "save_invite", type_="primary")
        self.button(row, "返回运行中心", self.start, "back")

    def issue(self):
        from datetime import datetime

        station = self.vars["station"].get()
        dest = filedialog.asksaveasfilename(
            parent=self.tk,
            title="保存到受控介质",
            filetypes=[("JSON", "*.json")],
            defaultextension=".json",
            initialfile=station + "-" + stamp() + ".json",
        )
        if dest:

            def issued(expiration):
                self.start()
                self.notice(
                    station
                    + " 配对文件已生成。有效期至 "
                    + datetime.fromtimestamp(expiration).strftime("%Y-%m-%d %H:%M:%S")
                )

            self.run("正在核对登记状态…", lambda: self.api.invite(station, dest), issued)

    def launch(self, supervisor):
        job = (lambda: self.api.launch("desk")) if supervisor else self.api.launch
        self.run(
            "正在发送启动请求…",
            job,
            lambda _: self.notice("已发送启动请求。请在新窗口核对启动结果，勿重复启动。"),
        )

    def diagnostics(self):
        self.page(
            "health", "运维诊断", "检查数据目录及已部署组件。诊断无需停止业务，导出前请核对检查范围。"
        )
        if not self.saved:
            self.button(self.row(top=12), "核验交接包", self.verify_page, "verify")
            self.note(
                self.body, "当前未读取到有效的部署信息。请先到首页完成部署或重试读取。", AMBER, top=14
            )
            self.button(self.row(top=14), "返回首页", self.start, "start")
            return
        self.note(self.body, "导出包仅供授权维护人员排查问题，请通过可信渠道交接。", AMBER, top=12)
        row = self.row(top=16)
        self.button(row, "执行诊断", self.run_diagnostics, "diagnose", type_="primary")
        self.button(row, "导出诊断包", self.export_diagnostics, "export")
        self.button(row, "核验交接包", self.verify_page, "verify")

    def export_diagnostics(self):
        out = filedialog.asksaveasfilename(
            parent=self.tk,
            title="另存新诊断包",
            filetypes=[("ZIP", "*.zip")],
            defaultextension=".zip",
            initialfile="WH1-诊断-" + stamp() + ".zip",
        )
        if out:
            self.run_diagnostics(Path(out))

    def run_diagnostics(self, out=None):
        args = {key: Path(self.saved[key]) for key in ("business", "hub", "node") if self.saved[key]}

        def show(result):
            self.diagnostics()
            if out:
                self.save_digest(result["package_sha256"])
            self.checks(result)
            failures = sum(r["status"] == "FAIL" for r in result["checks"])
            warnings = sum(r["status"] == "WARN" for r in result["checks"])
            summary = f"诊断完成。失败 {failures} 项，提醒 {warnings} 项。"
            self.notice(
                summary + (("已保存诊断包至 " + str(out)) if out else "请逐项核对提示。"), bool(failures)
            )

        self.run("正在核查组件状态…", lambda: self.ops.diagnose(**args, out=out), show)

    def versions(self):
        self.page(
            "version", "版本与回退", "切换版本前请停止工作台、工位和中央服务，并另行保存可恢复的备份。"
        )
        try:
            self.build = self.api.version()
        except Exception as e:
            self.notice(problem(e), True)
            self.button(self.row(top=15), "重试读取", self.versions, "retry")
            return
        info = self.build
        box = self.panel(top=15)
        self.note(box, "当前版本　" + info["current"], INK, bold=True, size=17, top=0)
        self.note(box, "安装位置　" + info["root"])
        self.note(
            box,
            "升级时请核对安装程序来源、签名和摘要。关闭向导后，在原安装位置运行同一签名的高版本安装程序。",
            top=12,
        )
        box = self.panel()
        if info["previous"]:
            self.note(box, "可回退至　" + info["previous"], INK, size=17, bold=True, top=0)
            self.note(
                box, "回退将切换应用程序，不能替代业务数据恢复。请确认在途任务已封存、备份可用。", AMBER
            )
            self.button(self.row(box, top=14), "回退至上一版本", self.rollback, "rollback", type_="danger")
        else:
            self.note(box, "当前没有可用的上一版本。", SUB, top=0)

    def rollback(self):
        if self.api.version() != self.build:
            self.versions()
            self.notice("版本信息发生变化，请重新核对。", True)
            return
        if not messagebox.askyesno(
            "确认回退",
            "确认已停止相关程序并完成备份？将切换到 " + self.build["previous"] + "。",
            parent=self.tk,
            default="no",
        ):
            return

        def finished(_):
            self.closed_version = True
            self.page(
                "version",
                "已完成版本切换",
                "请关闭当前向导，再从原安装入口重新打开，复查版本并运行诊断。",
                "已完成回退。",
            )
            for button in self.nav.values():
                button.configure(state="disabled")
            self.button(self.row(top=16), "关闭向导", self.close, "close", type_="primary")

        self.run("正在核查运行状态并切换版本，请耐心等待…", self.api.rollback, finished)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    import ctypes

    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except AttributeError:
        pass
    root = tk.Tk()
    root.withdraw()
    try:
        from pilot import delivery, delivery_ops

        if args.self_test:
            from types import SimpleNamespace

            isolated = SimpleNamespace(
                version=lambda: dict(current="检查", previous="", root="."), profile=lambda: None
            )
            app = Wizard(root, isolated, delivery_ops)
            for screen in ("role_hub", "role_node", "role_desk"):
                app.actions[screen].invoke()
                root.update_idletasks()
            if not app.trusted or len(app.nav) != 4 or not app.actions:
                raise RuntimeError("Wizard startup failed")
            print(json.dumps({"wizard": True, "screens": len(app.nav), "configured": bool(app.saved)}))
            root.destroy()
            return
        Wizard(root, delivery, delivery_ops)
        root.deiconify()
        root.mainloop()
    except Exception:
        if not args.self_test:
            messagebox.showerror(
                "无法打开部署向导", "请检查安装位置和组件完整性，使用可信的完整安装包修复。", parent=root
            )
        raise


if __name__ == "__main__":
    main()
