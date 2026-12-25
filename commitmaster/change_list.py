"""The list of changed files, built to stay quick with thousands of them.

One ttk.Treeview holds every row (a widget per file froze the window at a few hundred files and
could not scroll past Tk's canvas limit). Findings are looked up on a worker thread and appear in
the list as they arrive. Space or a click on the box selects a file for the commit.
"""
from __future__ import annotations

import logging
import os
import queue
import threading
import tkinter as tk
from tkinter import ttk
from typing import Any, Callable, Dict, List, Optional, Tuple

from commitmaster import file_inspector, ui_kit
from commitmaster.app_styles import COLORS, FONTS

log = logging.getLogger("commitmaster.change_list")

ON, OFF = "☑", "☐"
STATUS_WORDS = {"M": "Modified", "MM": "Modified", "A": "Added", "AM": "Added", "D": "Deleted",
                "R": "Renamed", "U": "Conflict", "??": "New"}


class Flag:
    """Whether one file is selected. Same get/set as a Tk variable, without one per file."""
    __slots__ = ("_value", "_changed")

    def __init__(self, value: bool, changed: Optional[Callable[[], None]] = None) -> None:
        self._value, self._changed = bool(value), changed

    def get(self) -> bool:
        return self._value

    def set(self, value: bool) -> None:
        if bool(value) != self._value:
            self._value = bool(value)
            if self._changed:
                self._changed()


def issue_label(issues: List[Dict[str, Any]]) -> str:
    if not issues:
        return ""
    worst = next((i for s in ("security", "error") for i in issues if i.get("severity") == s), issues[0])
    word = {"security": "Security", "error": "Error"}.get(worst.get("severity"), "Warning")
    more = f" +{len(issues) - 1}" if len(issues) > 1 else ""
    return f"{word}, line {worst.get('line', 1)}{more}"


class ChangeList(tk.Frame):
    """host holds the selection (_gd_staged_vars); on_open(path) runs when a file is highlighted."""

    def __init__(self, parent, host, changes: List[Tuple[str, str]], *, rows: int = 10, compact: bool = False,
                 on_open: Optional[Callable[[str], None]] = None) -> None:
        super().__init__(parent, bg=COLORS["bg_input"])
        self.host, self.changes, self.on_open, self.compact = host, changes, on_open, compact
        self.issues: Dict[str, List[Dict[str, Any]]] = {}
        self._shown: Dict[str, bool] = {}
        self._job = None
        self._closed = threading.Event()

        bar = tk.Frame(self, bg=COLORS["bg_medium"], padx=10, pady=6)
        bar.pack(fill="x")
        self.count = tk.Label(bar, text="", font=FONTS["label_bold"], fg=COLORS["text_primary"], bg=COLORS["bg_medium"])
        self.count.pack(side="left")
        self.all_btn = ui_kit.button(bar, "Select none", self.toggle_all, kind="ghost", size="sm")
        self.all_btn.pack(side="right")
        self.scan_label = tk.Label(bar, text="", font=FONTS["caption"], fg=COLORS["text_secondary"],
                                   bg=COLORS["bg_medium"])
        self.scan_label.pack(side="right", padx=(0, 8))

        self._style()
        body = tk.Frame(self, bg=COLORS["bg_input"])
        body.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(body, columns=("on", "status", "path", "issue"), show="", selectmode="browse",
                                 height=max(1, min(rows, len(changes) or 1)), style="CM.Changes.Treeview")
        for column, width, stretch in (("on", 34, False), ("status", 34 if compact else 90, False),
                                       ("path", 160 if compact else 420, True),
                                       ("issue", 110 if compact else 170, False)):
            self.tree.column(column, width=width, minwidth=30, stretch=stretch, anchor="w")
        bars = ui_kit.scrollbar(body, "vertical", self.tree.yview)
        self.tree.configure(yscrollcommand=bars.set)
        bars.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.tag_configure("bad", foreground=COLORS["error"])
        self.tree.tag_configure("warn", foreground=COLORS["warning"])

        for index, (status, path) in enumerate(changes):
            on = self._selected(path)
            self._shown[path] = on
            self.tree.insert("", "end", iid=str(index), values=(ON if on else OFF, self._status(status),
                                                                self._file_text(path), ""))
        self.tree.bind("<Button-1>", self._click)
        self.tree.bind("<space>", self._space)
        self.tree.bind("<<TreeviewSelect>>", self._opened)
        self.tree.bind("<MouseWheel>", self._wheel)
        self.bind("<Destroy>", lambda e: self._closed.set() if e.widget is self else None)
        host._gd_file_list = self
        self._update_count()

    # -- looks --
    @staticmethod
    def _style() -> None:
        import tkinter.font as tkfont
        style = ttk.Style()
        style.layout("CM.Changes.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])     # no light border
        style.configure("CM.Changes.Treeview", background=COLORS["bg_input"], fieldbackground=COLORS["bg_input"],
                        foreground=COLORS["text_primary"], font=FONTS["body_sm"], borderwidth=0, relief="flat",
                        rowheight=tkfont.Font(font=FONTS["body_sm"]).metrics("linespace") + 10)
        style.map("CM.Changes.Treeview", background=[("selected", COLORS["accent_bg"])],
                  foreground=[("selected", COLORS["text_primary"])])

    def _status(self, status: str) -> str:
        return ("N" if status == "??" else status[:1]) if self.compact else STATUS_WORDS.get(status, status)

    def _file_text(self, path: str) -> str:
        folder, name = os.path.split(path)
        return f"{name}  ({folder})" if self.compact and folder else path

    # -- selection --
    def _selected(self, path: str) -> bool:
        flag = self.host._gd_staged_vars.get(path)
        return bool(flag and flag.get())

    def _toggle(self, row: str) -> None:
        flag = self.host._gd_staged_vars.get(self.changes[int(row)][1])
        if flag is not None:
            flag.set(not flag.get())
            self.refresh()

    def _click(self, event) -> Optional[str]:
        row = self.tree.identify_row(event.y)
        if row and self.tree.identify_column(event.x) == "#1":
            self.tree.focus_set()
            self.tree.focus(row)
            self._toggle(row)
            return "break"
        return None

    def _space(self, _event) -> str:
        row = self.tree.focus()
        if row:
            self._toggle(row)
        return "break"

    def toggle_all(self) -> None:
        flags = [self.host._gd_staged_vars[p] for _, p in self.changes if p in self.host._gd_staged_vars]
        target = not all(f.get() for f in flags)
        for flag in flags:
            flag.set(target)
        self.refresh()

    def schedule_refresh(self) -> None:
        if self._job is None:
            self._job = self.after(30, self.refresh)

    def refresh(self) -> None:
        """Show the current selection, touching only the rows that changed."""
        if self._job is not None:
            self.after_cancel(self._job)
            self._job = None
        for index, (_status, path) in enumerate(self.changes):
            on = self._selected(path)
            if on != self._shown.get(path):
                self._shown[path] = on
                self.tree.set(str(index), "on", ON if on else OFF)
        self._update_count()

    def _update_count(self) -> None:
        chosen, total = sum(self._shown.values()), len(self.changes)
        self.count.config(text=f"{chosen:,} of {total:,} selected")
        self.all_btn.config(text="Select none" if chosen == total and total else "Select all")

    # -- opening a file --
    def _opened(self, _event) -> None:
        row = self.tree.selection()
        if row and self.on_open:
            self.on_open(self.changes[int(row[0])][1])

    def show(self, path: str) -> None:
        for index, (_status, item) in enumerate(self.changes):
            if item == path:
                self.tree.selection_set(str(index))
                self.tree.focus(str(index))
                self.tree.see(str(index))
                return

    def _wheel(self, event) -> Optional[str]:
        first, last = self.tree.yview()
        if (event.delta < 0 and last < 0.9999) or (event.delta > 0 and first > 0.0001):
            self.tree.yview_scroll(-3 if event.delta > 0 else 3, "units")
            return "break"
        return None                                     # at the end: let the page scroll

    # -- findings --
    def scan(self, repo: str, done: Optional[Callable[[Dict[str, List[Dict[str, Any]]]], None]] = None) -> None:
        """Inspect every file on a worker thread and fill in the last column as results arrive."""
        found: "queue.Queue" = queue.Queue()
        total = len(self.changes)

        def work() -> None:
            failed = 0
            for index, (_status, path) in enumerate(self.changes):
                if self._closed.is_set():
                    return
                try:
                    issues = file_inspector.inspect_file(repo, path)
                except Exception as exc:                                    # noqa: BLE001
                    log.warning("Could not check a file: %s", type(exc).__name__)
                    issues, failed = [], failed + 1
                if issues:
                    found.put((index, issues))
                self._checked = index + 1
            found.put((None, failed))

        def show() -> None:
            if self._closed.is_set():
                return
            for _ in range(200):
                try:
                    index, value = found.get_nowait()
                except queue.Empty:
                    break
                if index is None:
                    self.scan_label.config(text=f"{value:,} could not be checked" if value else "")
                    if done:
                        done(self.issues)
                    return
                self.issues[self.changes[index][1]] = value
                self.tree.set(str(index), "issue", issue_label(value))
                bad = any(i.get("severity") in ("error", "security") for i in value)
                self.tree.item(str(index), tags=("bad" if bad else "warn",))
            self.scan_label.config(text=f"Checking {self._checked:,} of {total:,}")
            self.after(120, show)

        self._checked = 0
        threading.Thread(target=work, name="change-list-check", daemon=True).start()
        self.after(60, show)
