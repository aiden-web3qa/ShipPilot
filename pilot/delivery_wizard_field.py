"""Site checks with separate evidence capture and review steps."""

from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox

from pilot.delivery_wizard_ui import AMBER, EDGE, INK, RED, SUB, TEAL, Shell

STATES = {
    "PENDING": ("未录入", SUB),
    "REVIEW": ("待复核", AMBER),
    "FAIL": ("未通过", RED),
    "PASS": ("已通过", TEAL),
    "REJECT": ("已退回", RED),
}


def stamp():
    return datetime.now().strftime("%Y%m%d-%H%M%S")


class FieldWindow(Shell):
    report: dict = {}
    field_home = None

    def save_digest(self, value):
        box = self.panel()
        self.input(box, "hash", "交接包 SHA-256（请复制并独立保管）", value).configure(state="readonly")
        self.controls.pop()

    def verify_page(self):
        self.page(
            "health",
            "核验交接包",
            "请选择诊断包或验收包，并填写由交付方独立提供的 SHA-256。核验只确认内容与摘要一致。",
        )
        box = self.panel()
        self.input(
            box,
            "file",
            "交接包",
            browse=lambda: filedialog.askopenfilename(
                parent=self.tk, title="选择交接包", filetypes=[("ZIP", "*.zip")]
            ),
        )
        self.input(box, "expect", "独立保管的 SHA-256")
        self.button(self.row(top=14), "开始核验", self.verify_package, "verify_run", type_="primary")

    def verify_package(self):
        path = self.vars["file"].get().strip()
        expected = self.vars["expect"].get().strip()
        if not path or not expected:
            self.notice("请提供交接包及独立摘要。", True)
            return

        def show(result):
            if result["kind"] == "field":
                label = "模拟验收包" if result["simulated"] else "现场记录包"
                alert = not result["complete"]
                outcome = (
                    "验收未完成，需逐项复核"
                    if alert
                    else ("仅完成模拟演练" if result["simulated"] else "现场记录已复核，仍需独立签认")
                )
            else:
                label = "诊断包"
                alert = not result["ok"]
                outcome = "诊断有故障，请处理后复查" if alert else "未检出失败项，仍需逐项核对警告"
            self.notice(f"{label}内容与摘要一致。{outcome}。未授权投产。", alert)

        self.run("正在核验交接包…", lambda: self.ops.verify(Path(path), expected), show)

    def field(self):
        if self.field_home:
            self.read_field(self.field_home)
            return
        self.page("field", "现场验收", "为每次走查使用单独的目录。业务数据与验收记录分开存放。")
        box = self.panel(top=18)
        self.note(box, "继续上次验收", INK, bold=True, size=17, top=0)
        self.note(box, "打开已有记录，按项目录入、复核或导出。")
        self.button(self.row(box, top=12), "打开已有目录", self.open_field, "open_field")
        box = self.panel()
        self.note(box, "创建验收记录", INK, bold=True, size=17, top=0)
        self.input(box, "site", "现场名称", "WH1")
        self.choice(box, "mode", (("demo", "模拟演练"), ("site", "现场实测")), "demo")
        self.note(box, "未连接真实设备时选「模拟演练」。两种记录不能互转，也不会自动开通生产权限。", AMBER)
        self.button(
            self.row(box, top=14), "选择保存位置并创建", self.new_field, "new_field", type_="primary"
        )

    def leave_field(self):
        self.field_home = None
        self.report = {}
        self.field()

    def open_field(self):
        folder = filedialog.askdirectory(parent=self.tk, title="打开验收记录目录", mustexist=True)
        if folder:
            self.read_field(Path(folder))

    def read_field(self, home):
        self.run(
            "正在核对验收记录…",
            lambda: self.ops.field_status(home),
            lambda result: self.field_list(result, home),
        )

    def new_field(self):
        demo = self.vars["mode"].get() == "demo"
        site = self.vars["site"].get().strip()
        if not site:
            self.notice("请输入现场名称。", True)
            return
        if not demo and not messagebox.askyesno(
            "确认现场实测",
            "请确认本次使用真实设备与现场证据。模拟数据只能填入模拟演练记录。",
            parent=self.tk,
            default="no",
        ):
            return
        folder = filedialog.askdirectory(
            parent=self.tk, title="选择上级目录，将在其中新建验收文件夹", mustexist=True
        )
        if not folder:
            return
        home = Path(folder) / (("演练-" if demo else "实测-") + stamp())
        self.run(
            "正在创建独立记录…",
            lambda: self.ops.field_init(home, simulated=demo, site=site),
            lambda result: self.field_list(result, home),
        )

    def field_name(self):
        return ("模拟演练" if self.report["simulated"] else "现场实测") + "   /   " + self.report["site"]

    def field_list(self, report, home=None):
        self.field_home = home or self.field_home
        self.report = report
        items = report["cases"]
        passed = sum(c["status"] == "PASS" and c.get("intact") is not False for c in items)
        waiting = sum(c["status"] == "REVIEW" for c in items)
        self.page(
            "field",
            self.field_name(),
            f"共 {len(items)} 项，已通过 {passed} 项，待复核 {waiting} 项。最后签认前请先完成其余项目。",
            str(self.field_home),
        )
        if report["simulated"]:
            tip = "模拟记录仅供演练，不作现场签认。"
        elif report["ready"]:
            tip = "记录已齐备。请另行办理现场签字和生产授权。"
        else:
            tip = "请保留证据原件和验收目录，逐项完成录入与复核。"
        self.note(self.body, tip, AMBER, bold=True, top=10)
        if report.get("package_sha256"):
            self.save_digest(report["package_sha256"])
        if any(c.get("intact") is False for c in items):
            self.note(self.body, "原件缺失或已变化。请核对下方标为「原件异常」的记录。", RED, bold=True)
        actions = self.row(top=14)
        self.button(actions, "导出验收包", self.export_field, "export", type_="primary")
        self.button(actions, "刷新记录", self.field, "refresh")
        self.button(actions, "切换目录", self.leave_field, "switch")
        box = self.panel(top=16, pad=10)
        for item in items:
            line = self.row(box, top=4, bottom=4)
            name, color = ("原件异常", RED) if item.get("intact") is False else STATES[item["status"]]
            self.button(
                line,
                "查看",
                lambda current=item: self.item_page(current),
                item["id"],
                side="right",
                type_="link",
            )
            self.label(line, name, 13, color, True).pack(side="right")
            self.label(line, item["id"], 14, SUB, True).pack(side="left", padx=self.px(6))
            self.wrap(self.label(line, item["title"], 14, INK, True)).pack(
                side="left", fill="x", expand=True, padx=self.px(6)
            )
            self.row(box, bg=EDGE).configure(height=1)

    def export_field(self):
        out = filedialog.asksaveasfilename(
            parent=self.tk,
            title="保存至新 ZIP 文件",
            filetypes=[("ZIP", "*.zip")],
            defaultextension=".zip",
            initialfile=("演练记录-" if self.report["simulated"] else "现场记录-") + stamp() + ".zip",
        )
        if not out:
            return

        def saved(report):
            self.field_list(report)
            self.notice("已保存至 " + out + "。原始证据请单独保管。")

        home = self.field_home
        self.run("正在复核并导出验收记录…", lambda: self.ops.export(home, Path(out)), saved)

    def item_page(self, item, mode="view"):
        status = item["status"]
        title, color = ("原件异常", RED) if item.get("intact") is False else STATES[status]
        self.page("field", item["id"] + "    " + item["title"], item["criterion"], str(self.field_home))
        line = self.row(top=12)
        self.button(line, "返回清单", self.field, "back")
        self.label(line, title, 14, color, True).pack(side="right")
        self.note(self.body, self.field_name(), TEAL, bold=True)
        if mode == "record":
            self.form(item)
            return
        if status != "PENDING":
            box = self.panel()
            self.note(
                box,
                ("记录结果　通过" if item["passed"] else "记录结果　未通过"),
                TEAL if item["passed"] else RED,
                bold=True,
                size=16,
                top=0,
            )
            for key, label in (
                ("operator", "经办人"),
                ("shift", "时间与班次"),
                ("device", "设备和版本"),
                ("target", "批准目标"),
                ("observation", "现场观测"),
                ("remedy", "异常处理"),
                ("evidence", "证据位置"),
                ("sha256", "SHA-256"),
                ("reviewer", "复核人"),
                ("note", "复核说明"),
            ):
                if item.get(key):
                    self.note(
                        box,
                        label + "　" + str(item[key]),
                        INK if key in ("note", "observation") else SUB,
                        top=7,
                    )
        if status == "REVIEW":
            self.review_form(item)
        block = item["id"] == "DR15" and any(
            i["id"] != "DR15" and (i["status"] != "PASS" or i.get("intact") is False)
            for i in self.report["cases"]
        )
        if block:
            self.note(self.body, "其余项目尚未全部通过，暂不能录入最终签认。", AMBER, top=14)
        else:
            self.button(
                self.row(top=16),
                "录入观测" if status == "PENDING" else "重新录入",
                lambda: self.item_page(item, "record"),
                "record",
                type_="primary" if status == "PENDING" else "plain",
            )

    def form(self, item):
        box = self.panel()
        self.note(box, "只填写本项观测。请勿录入密码、面单原文或访问密钥。", AMBER, top=0)
        for key, label in (
            ("operator", "经办人"),
            ("shift", "时间与班次"),
            ("device", "设备和版本"),
            ("target", "批准目标"),
            ("observation", "现场观测"),
        ):
            self.input(box, key, label)
        self.input(
            box,
            "evidence",
            "证据原件（仅登记摘要，请保留原件）",
            browse=lambda: filedialog.askopenfilename(parent=self.tk, title="选择本地证据文件"),
        )
        self.choice(box, "passed", (("no", "未通过"), ("yes", "通过")), "no")
        self.input(box, "remedy", "异常处理（未通过时必填）")
        actions = self.row(top=12)
        self.button(actions, "提交复核", lambda: self.submit(item), "submit", type_="primary")
        self.button(actions, "取消", lambda: self.item_page(item), "cancel")

    def submit(self, item):
        values = {k: v.get().strip() for k, v in self.vars.items()}
        passed = values.pop("passed") == "yes"
        if any(not v for k, v in values.items() if k != "remedy" or not passed):
            self.notice("请补全观测与证据。未通过时还需记录异常处理。", True)
            return
        if item["status"] != "PENDING" and not messagebox.askyesno(
            "重新录入", "本项将重新等待复核，既有结论保留在历史中。确认提交？", parent=self.tk, default="no"
        ):
            return
        home = self.field_home
        self.run(
            "正在核对原件并写入观测…",
            lambda: self.ops.record(home, item["id"], expected=item, passed=passed, **values),
            self.field_list,
        )

    def review_form(self, item):
        box = self.panel()
        self.note(box, "请由另一人核对证据和结论。认可失败记录后，本项仍为未通过。", AMBER, top=0)
        self.input(box, "reviewer", "复核人")
        self.input(box, "note", "复核说明")
        self.choice(box, "approved", (("no", "退回重录"), ("yes", "认可本次结论")), "no")
        self.button(self.row(box, top=14), "确认复核", lambda: self.review(item), "review", type_="primary")

    def review(self, item):
        reviewer = self.vars["reviewer"].get().strip()
        note = self.vars["note"].get().strip()
        approved = self.vars["approved"].get() == "yes"
        if not reviewer or not note:
            self.notice("请填写复核人和复核说明。", True)
            return
        home = self.field_home
        self.run(
            "正在核验证据和复核身份…",
            lambda: self.ops.review(
                home, item["id"], expected=item, reviewer=reviewer, note=note, approved=approved
            ),
            self.field_list,
        )
