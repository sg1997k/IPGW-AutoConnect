"""IPv6 下载页。所有 Tk 操作均在主线程执行。"""
import os
import queue
import threading
from pathlib import Path
from tkinter import filedialog, TclError

import customtkinter as ctk

import ipv6_download as v6
import sso_core as core

BLUE, DARK, PALE = "#00539C", "#003D74", "#E8F1FA"
TEXT, MUTED, LINE = "#16222F", "#536A80", "#DCE5EF"
OK, BAD = "#137A54", "#B33327"
SAMPLE = "https://mirrors.tuna.tsinghua.edu.cn/ubuntu-releases/24.04/SHA256SUMS"


def size(n):
    if n is None:
        return "大小未知"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.2f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


def font(points=13, bold=False):
    return ctk.CTkFont(family="Microsoft YaHei UI", size=points, weight="bold" if bold else "normal")


def card(parent):
    box = ctk.CTkFrame(parent, fg_color="white", corner_radius=12, border_width=1, border_color=LINE)
    box.grid_columnconfigure(0, weight=1)
    return box


def link(parent, text, action):
    return ctk.CTkButton(parent, text=text, command=action, font=font(12), width=44, height=26,
                         fg_color="transparent", hover_color=PALE, text_color=BLUE)


class DownloadPane(ctk.CTkFrame):
    def __init__(self, parent, notify):
        super().__init__(parent, fg_color="transparent")
        self.notify = notify
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.busy = False
        self.target = None
        self.result = None
        self.previous_balance = None
        self.source = None
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        box = card(self)
        box.grid(row=0, column=0, sticky="ew")
        header = ctk.CTkFrame(box, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 4))
        ctk.CTkLabel(header, text="文件直链", text_color=TEXT, font=font(14, True)).pack(side="left")
        self.paste = link(header, "粘贴", self._paste)
        self.paste.pack(side="right")
        self.example = link(header, "填入示例", lambda: self._set_url(SAMPLE))
        self.example.pack(side="right", padx=4)
        self.url = ctk.CTkEntry(box, placeholder_text="https://…", height=38, font=font(),
                                border_color=LINE, fg_color="#FBFCFE")
        self.url.grid(row=1, column=0, sticky="ew", padx=16)
        self.url.bind("<Return>", lambda _: self._start(True))
        self.url.bind("<KeyRelease>", lambda _: self._edited())
        self.mirror = link(box, "改用清华镜像", self._mirror)
        self.mirror.grid(row=2, column=0, sticky="w", padx=14, pady=(4, 0))
        self.mirror.grid_remove()
        self.sha = ctk.CTkEntry(box, placeholder_text="SHA-256 校验值（可选）", height=34,
                                font=font(12), border_color=LINE, fg_color="#FBFCFE")
        self.sha.grid(row=3, column=0, sticky="ew", padx=16, pady=(10, 16))

        details = card(self)
        details.grid(row=1, column=0, sticky="nsew", pady=10)
        details.grid_rowconfigure(3, weight=1)
        self.status = ctk.CTkLabel(details, text="", font=font(14, True), anchor="w",
                                    justify="left", wraplength=330)
        self.status.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 2))
        self.peer = ctk.CTkLabel(details, text="", font=font(12), text_color=MUTED, anchor="w",
                                  justify="left", wraplength=330)
        self.peer.grid(row=1, column=0, sticky="ew", padx=18)
        self.bar = ctk.CTkProgressBar(details, height=7, fg_color=PALE, progress_color=BLUE)
        self.bar.grid(row=2, column=0, sticky="ew", padx=18, pady=(14, 6))
        self.stats = ctk.CTkLabel(details, text="", text_color=TEXT, font=font(12), anchor="nw",
                                   justify="left", wraplength=330)
        self.stats.grid(row=3, column=0, sticky="nsew", padx=18, pady=(0, 4))
        self.actions = ctk.CTkFrame(details, fg_color="transparent")
        self.actions.grid(row=4, column=0, sticky="ew", padx=12, pady=(0, 10))
        self.copy = link(self.actions, "复制 SHA-256", self._copy)
        self.copy.pack(side="left")
        link(self.actions, "打开文件夹", self._folder).pack(side="right")
        self.actions.grid_remove()

        balance = card(self)
        balance.grid(row=2, column=0, sticky="ew")
        self.balance = ctk.CTkLabel(balance, text="校园网余量  —", font=font(12), text_color=MUTED)
        self.balance.grid(row=0, column=0, sticky="w", padx=(18, 0), pady=9)
        self.refresh = link(balance, "刷新余量", self._refresh)
        self.refresh.grid(row=0, column=1, padx=(4, 12))

        bottom = ctk.CTkFrame(self, fg_color="transparent")
        bottom.grid(row=3, column=0, sticky="ew", pady=(12, 0))
        bottom.grid_columnconfigure(0, weight=2)
        bottom.grid_columnconfigure(1, weight=3)
        self.check = ctk.CTkButton(bottom, text="检测线路", height=38, width=90, font=font(13, True),
                                    fg_color="white", text_color=BLUE, border_width=1, border_color=LINE,
                                    hover_color=PALE, command=self._secondary)
        self.check.grid(row=0, column=0, sticky="ew", padx=(0, 5))
        self.save = ctk.CTkButton(bottom, text="另存并下载", height=38, width=120, font=font(13, True),
                                   fg_color=BLUE, hover_color=DARK, command=self._primary)
        self.save.grid(row=0, column=1, sticky="ew", padx=(5, 0))
        self._edited()

    def _paste(self):
        try:
            self._set_url(self.clipboard_get().strip())
        except TclError:
            self._status("剪贴板中没有文本", BAD)

    def _set_url(self, url):
        self.url.delete(0, "end")
        self.url.insert(0, url)
        self._edited()

    def _edited(self):
        url = self.url.get().strip()
        if self.busy or url == self.source:
            return
        self.source = url
        self.target = self.result = None
        self.actions.grid_remove()
        if v6.mirror_url(url):
            self.mirror.grid()
        else:
            self.mirror.grid_remove()
        self._status("仅 IPv6 直连", BLUE)
        self.peer.configure(text="跳过系统代理。任一跳无法直连就停止。")
        self.bar.set(0)
        self.bar.grid_remove()
        self.stats.configure(text="检测线路只请求文件首字节。")
        self.check.configure(text="检测线路")
        self.save.configure(text="另存并下载")

    def _mirror(self):
        url = v6.mirror_url(self.url.get().strip())
        if url:
            self._set_url(url)

    def _status(self, text, color=TEXT):
        self.status.configure(text=text, text_color=color)

    def _secondary(self):
        if self.busy:
            return
        if self._can_resume():
            self.target = None
            self._start(False)
        else:
            self._start(True)

    def _primary(self):
        if self.busy:
            self.stop.set()
            self.save.configure(text="正在停止…", state="disabled")
        else:
            self._start(False)

    def _can_resume(self):
        return self.target is not None and v6.can_resume(self.source, self.target)

    def _start(self, checking):
        if self.busy:
            return
        self._edited()
        url = self.source
        try:
            name = v6.suggested_name(url)
        except v6.DownloadError as error:
            self._status(str(error), BAD)
            return
        if not checking and not self._can_resume():
            path = filedialog.asksaveasfilename(parent=self, title="保存文件", initialfile=name,
                                                 confirmoverwrite=False)
            if not path:
                return
            self.target = Path(path)
        self.actions.grid_remove()
        self.stop.clear()
        self.busy = True
        self.bar.set(0)
        self.bar.grid_remove()
        self._status("正在检测 IPv6 线路…" if checking else "正在连接下载站…", BLUE)
        self.peer.configure(text="")
        self.stats.configure(text="")
        for widget in (self.check, self.url, self.sha, self.example, self.paste, self.mirror):
            widget.configure(state="disabled")
        self.save.configure(text="取消检测" if checking else "停止下载")
        target = None if checking else self.target
        threading.Thread(target=self._worker, args=(url, target, self.sha.get().strip()),
                         daemon=True).start()
        self.after(80, self._poll)

    def _worker(self, url, target, expected):
        try:
            if target is None:
                result = v6.probe(url, self.stop)
            else:
                result = v6.download(url, target, stop=self.stop, progress=self.events.put,
                                     expected_sha256=expected)
        except v6.Cancelled:
            result = v6.Cancelled("已取消检测" if target is None else "已停止下载")
        except v6.DownloadError as exc:
            result = exc
        except Exception as exc:
            result = v6.DownloadError("操作失败（%s）" % type(exc).__name__)
        self.events.put(result)

    def _route(self, route):
        hops = f"  ·  {route.hops} 次跳转" if route.hops else ""
        self.peer.configure(text=f"{route.host}{hops}\n{route.peer}")

    def _poll(self):
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                self.after(100, self._poll)
                return
            if isinstance(event, v6.Progress):
                self._route(event.route)
                self.bar.grid()
                total = event.route.total
                frac = event.done / total if total else 0
                self.bar.set(frac)
                self._status(f"正在下载   {frac:.1%}" if total else "正在下载", BLUE)
                self.stats.configure(text=f"{size(event.done)} / {size(total)}    {size(event.speed)}/s")
                self.save.configure(text="暂停下载" if event.route.resumable else "停止下载")
                continue
            self.busy = False
            for widget in (self.check, self.save, self.url, self.sha, self.example, self.paste, self.mirror):
                widget.configure(state="normal")
            resume = self._can_resume()
            self.check.configure(text="另存为…" if resume else "检测线路")
            self.save.configure(text="继续下载" if resume else "另存并下载")
            if isinstance(event, v6.DownloadError):
                self._status(str(event), MUTED if isinstance(event, v6.Cancelled) else BAD)
                self.stats.configure(text="已保留进度，可继续下载。" if resume else "")
                if not resume:
                    self.bar.set(0)
                    self.bar.grid_remove()
            elif isinstance(event, v6.Route):
                self._route(event)
                self._status("IPv6 直连可用", OK)
                self.stats.configure(text=v6.suggested_name(self.source)[:45] + "\n" +
                                     size(event.total) + ("  ·  支持续传" if event.resumable else ""))
            else:
                self.result = event
                self._route(event.route)
                self.bar.set(1)
                self._status("下载完成" + ("，校验通过" if self.sha.get().strip() else ""), OK)
                self.stats.configure(text=f"{size(event.size)}  ·  {self.target.name[:45]}")
                self.copy.configure(text="复制 SHA-256")
                self.actions.grid()
                if not self.winfo_viewable():
                    self.notify("IPv6 下载完成", size(event.size))
            return

    def _copy(self):
        self.clipboard_clear()
        self.clipboard_append(self.result.sha256)
        self.copy.configure(text="已复制")

    def _folder(self):
        try:
            os.startfile(self.target.parent)
        except OSError:
            self._status("无法打开保存目录", BAD)

    def set_balance(self, value):
        label = "校园网余量  " + (size(value) if value is not None else "暂不可用")
        if value is not None and self.previous_balance is not None:
            diff = value - self.previous_balance
            if diff:
                label += f"  ({diff / 1024**2:+.1f} MiB)"
        self.previous_balance = value
        self.balance.configure(text=label)

    def _refresh(self):
        self.refresh.configure(state="disabled", text="查询中…")
        result = queue.Queue()

        def worker():
            try:
                response = core.query_status()
                result.put(int(response["info"]["remain_bytes"]) if response["online"] else None)
            except Exception:
                result.put(None)

        def poll():
            if result.empty():
                self.after(150, poll)
                return
            self.set_balance(result.get())
            self.refresh.configure(state="normal", text="刷新余量")
        threading.Thread(target=worker, daemon=True).start()
        self.after(150, poll)
