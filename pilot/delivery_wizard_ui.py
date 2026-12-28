"""Window shell shared by the Windows setup and operations pages."""

import gc
import tkinter as tk
from queue import Empty, Queue
from threading import Thread
from tkinter import ttk

NAV = "#122f3b"
TEAL = "#076b62"
PAPER = "#ffffff"
INK = "#162f40"
SUB = "#516875"
BASE = "#f2f5f6"
EDGE = "#d7e2e5"
AMBER = "#875011"
RED = "#ac352a"
MINT = "#eaf7f3"


def problem(error):
    if isinstance(error, ValueError) and str(error).strip():
        return " ".join(str(error).split())[:200]
    if isinstance(error, PermissionError):
        return "操作被拒绝。请确认正在使用正确的 Windows 账户，并检查目录权限。"
    if isinstance(error, OSError):
        return "文件或服务不可用。请检查路径、磁盘空间和运行状态后重试。"
    return "操作未完成。请重试并在「运维诊断」中核查运行环境。"


class Shell:
    """All Tk calls run in the GUI thread, including completion handlers."""

    def __init__(self, root, api, ops):
        self.tk = root
        self.api = api
        self.ops = ops
        self.canvas: tk.Canvas
        self.busy = False
        self.closed_version = False
        self.done: Queue = Queue()
        self.actions: dict[str, tk.Button] = {}
        self.controls: list = []
        self.vars: dict[str, tk.StringVar] = {}
        self.nav: dict[str, tk.Button] = {}
        self.scale = min(3.0, max(1.0, round(root.winfo_fpixels("1i") / 96, 2)))
        x = self.px
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        w, h = min(sw - x(24), x(968)), min(sh - x(94), x(718))
        root.geometry(f"{w}x{h}+{(sw - w) // 2}+{max(x(8), (sh - h - x(48)) // 2)}")
        root.minsize(min(x(735), w), min(x(474), h))
        root.title("发货留证   ·   部署与运维")
        root.configure(bg=BASE)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<MouseWheel>", self._wheel)
        root.bind("<FocusIn>", self._reveal, add=True)
        root.bind("<Prior>", lambda _: self.canvas.yview_scroll(-1, "pages"))
        root.bind("<Next>", lambda _: self.canvas.yview_scroll(1, "pages"))
        root.report_callback_exception = lambda _, exc, __: self.notice(problem(exc), True)
        self.rail = tk.Frame(root, bg=NAV, width=x(174), bd=0)
        self.rail.pack(side="left", fill="y")
        self.rail.pack_propagate(False)
        logo = self.row(self.rail, top=26, bottom=30, pad=15)
        icon = tk.Canvas(logo, width=x(29), height=x(28), bg=NAV, highlightthickness=0)
        icon.pack(side="left", padx=(0, x(9)))
        for line in (
            (2, 8, 14, 2, 26, 8, 26, 21, 14, 27, 2, 21, 2, 8, 14, 14, 26, 8),
            (14, 14, 14, 26),
            (8, 5, 20, 11, 20, 16),
        ):
            icon.create_line(*(x(i) for i in line), fill="#86ebcb", width=x(2), joinstyle="round")
        self.label(logo, "发货留证", 19, PAPER, True).pack(side="left")
        self.label(self.rail, "本机管理", 12, "#a6c0c7", True).pack(anchor="w", padx=x(22), pady=(0, x(10)))
        box = self.row(self.rail, top=0, bottom=17, pad=16, side="bottom")
        self.label(box, "WH1    /    WINDOWS", 12, "#94b7bd", True).pack(anchor="w")
        self.version_text = self.label(box, "", 12, "#cde4e6")
        self.version_text.pack(fill="x", pady=(x(4), 0))

        main = tk.Frame(root, bg=BASE)
        main.pack(side="left", fill="both", expand=True)
        strip = self.row(main, bg=PAPER, pad=0)
        self.title = self.label(strip, "", 15, TEAL, True)
        self.title.pack(side="left", padx=x(24), pady=x(14))
        self.label(strip, "模拟业务   ·   生产未开放", 12, AMBER, True, "#fff3df", 8, 4).pack(
            side="right", padx=x(21)
        )
        tk.Frame(main, bg=EDGE, height=1).pack(fill="x")

        footer = self.row(main, bg=PAPER, side="bottom")
        self.progress = ttk.Progressbar(footer, mode="indeterminate", length=x(65))
        self.status = self.label(footer, "", 13, SUB)
        self.status.pack(side="left", fill="x", expand=True, padx=x(20), pady=x(10))
        self.wrap(self.status)
        tk.Frame(main, bg=EDGE, height=1).pack(side="bottom", fill="x")
        self.canvas = tk.Canvas(
            main, bg=BASE, highlightthickness=0, bd=0, yscrollincrement=x(14), takefocus=False
        )
        bar = ttk.Scrollbar(main, orient="vertical", command=self.canvas.yview, takefocus=False)
        self.canvas.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        liner = tk.Frame(self.canvas, bg=BASE)
        self.body = tk.Frame(liner, bg=BASE)
        self.body.pack(fill="x", padx=x(23), pady=(x(21), x(36)))
        window = self.canvas.create_window(0, 0, window=liner, anchor="nw")
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(window, width=e.width))
        liner.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")))

    def px(self, value):
        return int(round(self.scale * value))

    def font(self, size, bold=False):
        return "Microsoft YaHei UI", -self.px(size), "bold" if bold else "normal"

    def _wheel(self, event):
        self.canvas.yview_scroll(-3 if event.delta > 0 else 3, "units")

    def _reveal(self, event):
        w = event.widget
        if not str(w).startswith(str(self.body) + "."):
            return
        y = w.winfo_rooty() - self.canvas.winfo_rooty()
        delta = y + w.winfo_height() - self.canvas.winfo_height()
        if y < 0 or delta > 0:
            height = self.canvas.bbox("all")[3]
            top = self.canvas.canvasy(0) + (y - self.px(12) if y < 0 else delta + self.px(12))
            self.canvas.yview_moveto(max(top, 0) / max(height, 1))

    def row(self, parent=None, *, top=0, bottom=0, pad=0, bg="", side="top"):
        parent = parent or self.body
        w = tk.Frame(parent, bg=bg or parent["bg"], bd=0)
        w.pack(side=side, fill="x", padx=self.px(pad), pady=(self.px(top), self.px(bottom)))
        return w

    def panel(self, *, bg=PAPER, border=EDGE, top=10, pad=16):
        w = self.row(top=top, bg=bg)
        w.configure(highlightthickness=1, highlightbackground=border)
        return self.row(w, top=pad, bottom=pad, pad=pad)

    def label(self, parent, text, size=14, color=INK, bold=False, bg="", pad=0, vertical=0):
        return tk.Label(
            parent,
            text=text,
            anchor="w",
            justify="left",
            bd=0,
            padx=self.px(pad),
            pady=self.px(vertical),
            fg=color,
            bg=bg or parent["bg"],
            font=self.font(size, bold),
        )

    def wrap(self, label):
        label.configure(wraplength=self.px(490))
        label.bind("<Configure>", lambda e: label.configure(wraplength=max(20, e.width - self.px(2))))
        return label

    def note(self, parent, text, color=SUB, *, size=14, bold=False, top=5):
        value = self.wrap(self.label(parent, text, size, color, bold))
        value.pack(fill="x", pady=(self.px(top), 0))
        return value

    def button(self, parent, text, command, key, *, type_="plain", side="left", enabled=True):
        fill, fg, over, active = {
            "plain": ("#e4edf0", INK, "#d1e4e6", TEAL),
            "primary": (TEAL, PAPER, "#08564f", PAPER),
            "danger": ("#ffede9", RED, "#fbdcd4", RED),
            "nav": (NAV, "#d3e6e9", "#234654", PAPER),
            "link": (PAPER, TEAL, MINT, TEAL),
        }[type_]
        nav = type_ == "nav"
        x = self.px

        def invoke():
            if not self.busy and (not self.closed_version or key == "close"):
                command()

        w = tk.Button(
            parent,
            text=text,
            command=invoke,
            anchor="w" if nav else "center",
            font=self.font(15 if nav else 14, True),
            bg=fill,
            fg=fg,
            bd=0,
            relief="flat",
            activebackground=over,
            activeforeground=active,
            cursor="hand2",
            highlightthickness=1,
            highlightcolor="#db8d29",
            highlightbackground=parent["bg"],
            padx=x(13),
            pady=x(10 if nav else 7),
            takefocus=True,
            disabledforeground="#7e9198",
        )
        w.bind("<Return>", lambda _: w.invoke())
        if nav:
            w.pack(fill="x", padx=x(10), pady=x(2))
            self.nav[key] = w
        else:
            w.pack(side=side, padx=(0, x(8)) if side == "left" else (x(8), 0))
            self.actions[key] = w
            if enabled:
                self.controls.append(w)
            else:
                w.configure(state="disabled", bg="#dfe8ea", cursor="")
        return w

    def input(self, parent, key, label, value="", browse=None):
        self.note(parent, label, INK, bold=True, top=9)
        row = self.row(parent, top=5)
        var = tk.StringVar(master=self.tk, value=value)
        self.vars[key] = var
        if browse:
            self.button(row, "选择文件", lambda: self.pick(var, browse), key + "_pick", side="right")
        frame = tk.Frame(row, bg=PAPER, highlightbackground="#afc4c9", highlightthickness=1)
        frame.pack(fill="x", expand=True, side="left")
        w = tk.Entry(
            frame,
            textvariable=var,
            bd=0,
            font=self.font(15),
            fg=INK,
            bg=PAPER,
            insertbackground=TEAL,
            width=1,
            selectbackground=TEAL,
            selectforeground=PAPER,
            relief="flat",
        )
        w.pack(fill="x", padx=self.px(8), pady=self.px(6))
        w.bind("<FocusIn>", lambda _: frame.configure(highlightbackground=TEAL))
        w.bind("<FocusOut>", lambda _: frame.configure(highlightbackground="#afc4c9"))
        self.controls.append(w)
        return w

    def pick(self, var, browse):
        path = browse()
        if path:
            var.set(path)

    def choice(self, parent, key, values, default):
        var = tk.StringVar(master=self.tk, value=default)
        self.vars[key] = var
        row = self.row(parent, top=7)
        for value, label in values:
            b = tk.Radiobutton(
                row,
                variable=var,
                value=value,
                text=label,
                bg=parent["bg"],
                fg=INK,
                font=self.font(14, True),
                activebackground=MINT,
                padx=self.px(4),
                bd=0,
            )
            b.pack(side="left", padx=(0, self.px(13)))
            self.controls.append(b)
        return var

    def page(self, section, heading, help_text, status=""):
        self.tk.focus_set()
        for widget in self.body.winfo_children():
            widget.destroy()
        self.actions.clear()
        self.controls.clear()
        self.vars.clear()
        for key, b in self.nav.items():
            active = section == key
            b.configure(bg="#12665f" if active else NAV, fg=PAPER if active else "#d3e6e9")
        self.title.configure(text=self.nav[section]["text"].strip())
        self.note(self.body, heading, INK, size=24, bold=True, top=0)
        if help_text:
            self.note(self.body, help_text, top=7)
        self.notice(status or "仅在本机操作。请妥善保管凭据和备份。")
        self.canvas.yview_moveto(0)

    def notice(self, text, error=False):
        self.status.configure(text=text, fg=RED if error else SUB)

    def close(self):
        if self.busy:
            self.notice("操作进行中，请等结果返回再关闭。", True)
        else:
            self.tk.destroy()

    def _running(self, on):
        self.busy = on
        for widget in [*self.nav.values(), *self.controls]:
            widget.configure(state="disabled" if on else "normal")
        if on:
            self.progress.pack(side="right", padx=self.px(10))
            self.progress.start()
        else:
            self.progress.stop()
            self.progress.pack_forget()

    def run(self, caption, task, success):
        """Serialize writes, keep dialogs on Tk's thread, and retain the form on errors."""
        if self.busy or self.closed_version:
            return
        self._running(True)
        self.notice(caption)

        def work():
            try:
                result = task()
            except Exception as e:
                self.done.put((False, problem(e)))
            else:
                self.done.put((True, result))

        def poll():
            try:
                ok, value = self.done.get_nowait()
            except Empty:
                self.tk.after(50, poll)
                return
            self._running(False)
            if ok:
                success(value)
            else:
                self.notice(value, True)

        # Collect old pages here, before a worker can finalize Tk variables off-thread.
        gc.collect()
        Thread(target=work, daemon=True).start()
        self.tk.after(50, poll)
