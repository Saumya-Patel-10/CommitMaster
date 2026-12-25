"""Commit composer - a GitHub-Desktop-style Summary + Description editor.

Key guarantees
  • Only files that are currently *selected* (and still modified) are ever used - for AI
    generation, validation, inspection and committing.  Stale selections from earlier
    scans are pruned by `sync_selection`.
  • Default strategy is one commit per file, each with its own Summary + Description.
"""
import os
import threading
import time
import tkinter as tk
from tkinter import messagebox, simpledialog
from typing import Dict, List, Optional, Tuple

from commitmaster import ai_messages, commit_core, commit_engine, file_inspector, git_ops, ui
from commitmaster import database as db
from commitmaster.app_styles import COLORS, FONTS, blend
from commitmaster.change_list import Flag
from commitmaster import ui_kit
from commitmaster.config import load_config
from commitmaster.operation_panel import OperationPanel

COMMIT_BTN = "#3a56b0"
COMMIT_BTN_HOVER = "#4a69cc"
SUMMARY_LIMIT = 72
PAGE_SIZE = 6                    # message boxes on screen at a time
STATUS_COLORS = {"M": "#f0883e", "MM": "#f0883e", "A": "#3fb950", "AM": "#3fb950", "D": "#f85149",
                 "??": "#58a6ff", "R": "#bc8cff", "U": "#f85149"}


# ══════════════════════════════════════════════════════════════════════════════
# Shared selection state (lives on the host window, UserDashboard)
# ══════════════════════════════════════════════════════════════════════════════

def ensure_state(host) -> None:
    """Create the composer attributes on the host window if they do not exist yet."""
    if not hasattr(host, "_gd_drafts"):
        host._gd_drafts = {}                       # {path: {"summary": str, "description": str}}
    if not hasattr(host, "_gd_unified"):
        host._gd_unified = {"summary": "", "description": ""}
    if not hasattr(host, "_gd_composer"):
        host._gd_composer = None
    # Individual commits are the default workflow
    if not getattr(host, "_gd_mode_initialised", False):
        host._gd_commit_mode_var.set("individual")
        host._gd_mode_initialised = True


def sync_selection(host, changes: List[Tuple[str, str]], sensitive_patterns: List[str]) -> None:
    """
    Reconcile checkbox / draft state with the files that are modified *right now*.
    Files that were committed or reverted since the last scan are dropped so they can
    never leak into a new selection, AI request or commit.
    """
    ensure_state(host)
    current = [p for _, p in changes]
    live = set(current)

    for stale in [p for p in host._gd_staged_vars if p not in live]:
        del host._gd_staged_vars[stale]
    for stale in [p for p in host._gd_drafts if p not in live]:
        del host._gd_drafts[stale]
    for legacy in ("_gd_file_comments", "_gd_file_comment_vars"):
        d = getattr(host, legacy, None)
        if isinstance(d, dict):
            for stale in [p for p in d if p not in live]:
                del d[stale]

    for _, path in changes:
        if path not in host._gd_staged_vars:
            sensitive = any(s in path.lower() for s in sensitive_patterns)
            host._gd_staged_vars[path] = Flag(not sensitive, lambda h=host: _selection_changed(h))
    host._gd_changes = changes


def reset_state(host) -> None:
    """Forget every selection / draft (used when the user switches repository)."""
    ensure_state(host)
    host._gd_staged_vars.clear()
    host._gd_drafts.clear()
    host._gd_unified = {"summary": "", "description": ""}
    host._gd_changes = []


def selected_paths(host) -> List[str]:
    """Selected files, in display order, restricted to files that are still modified."""
    return [p for _, p in host._gd_changes
            if p in host._gd_staged_vars and host._gd_staged_vars[p].get()]


def _selection_changed(host) -> None:
    for widget in (getattr(host, "_gd_composer", None), getattr(host, "_gd_file_list", None)):
        try:
            if widget is not None and widget.winfo_exists():
                widget.schedule_refresh()
        except tk.TclError:
            pass


# ══════════════════════════════════════════════════════════════════════════════
# Small widgets
# ══════════════════════════════════════════════════════════════════════════════

class PlaceholderEntry(tk.Entry):
    def __init__(self, parent, placeholder: str, **kw):
        super().__init__(parent, **kw)
        self._placeholder = placeholder
        self._normal_fg = kw.get("fg", COLORS["text_primary"])
        self._showing = False
        self.bind("<FocusIn>", lambda e: self._hide())
        self.bind("<FocusOut>", lambda e: self._show_if_empty())
        self._show_if_empty()

    def _show_if_empty(self):
        if not tk.Entry.get(self):
            self._showing = True
            self.insert(0, self._placeholder)
            self.config(fg=COLORS["text_muted"])

    def _hide(self):
        if self._showing:
            self.delete(0, "end")
            self.config(fg=self._normal_fg)
            self._showing = False

    def value(self) -> str:
        return "" if self._showing else tk.Entry.get(self).strip()

    def set_value(self, text: str):
        self._hide()
        self.delete(0, "end")
        self.insert(0, text or "")
        self.config(fg=self._normal_fg)
        self._showing = False
        if not text:
            self._show_if_empty()


class PlaceholderText(tk.Text):
    def __init__(self, parent, placeholder: str, **kw):
        super().__init__(parent, **kw)
        self._placeholder = placeholder
        self._normal_fg = kw.get("fg", COLORS["text_primary"])
        self._showing = False
        self.bind("<FocusIn>", lambda e: self._hide())
        self.bind("<FocusOut>", lambda e: self._show_if_empty())
        self._show_if_empty()

    def _show_if_empty(self):
        if not self.get("1.0", "end").strip():
            self._showing = True
            self.delete("1.0", "end")
            self.insert("1.0", self._placeholder)
            self.config(fg=COLORS["text_muted"])

    def _hide(self):
        if self._showing:
            self.delete("1.0", "end")
            self.config(fg=self._normal_fg)
            self._showing = False

    def value(self) -> str:
        return "" if self._showing else self.get("1.0", "end").strip()

    def set_value(self, text: str):
        self._hide()
        self.delete("1.0", "end")
        self.insert("1.0", text or "")
        self.config(fg=self._normal_fg)
        self._showing = False
        if not text:
            self._show_if_empty()


def _icon_button(parent, text, command, tip: str = "") -> tk.Button:
    b = tk.Button(parent, text=text, command=command, font=("Segoe UI", 11), fg=COLORS["text_secondary"],
                  bg=COLORS["bg_input"], activebackground=COLORS["bg_card_hover"],
                  activeforeground=COLORS["text_primary"], relief="flat", bd=0, cursor="hand2", padx=6, pady=1)
    b.bind("<Enter>", lambda e: b.config(fg=COLORS["text_primary"]))
    b.bind("<Leave>", lambda e: b.config(fg=COLORS["text_secondary"]))
    return b


# ══════════════════════════════════════════════════════════════════════════════
# The composer
# ══════════════════════════════════════════════════════════════════════════════

class CommitComposer(tk.Frame):
    """
    host     - window object holding the _gd_* state (UserDashboard)
    on_done  - called (on the UI thread) after a successful commit so the page can rescan
    """

    def __init__(self, parent, host, cfg: dict, on_done):
        super().__init__(parent, bg=COLORS["bg_card"])
        ensure_state(host)
        self.host, self.cfg, self.on_done = host, cfg, on_done
        self._fields: Dict[str, Tuple[PlaceholderEntry, PlaceholderText]] = {}
        self._refresh_job = None
        self._busy = False
        self._page = 0
        self._stop_model: Optional[threading.Event] = None
        self.panel = None

        # toolbar -----------------------------------------------------------
        bar = tk.Frame(self, bg=COLORS["bg_card"])
        bar.pack(fill="x", pady=(0, 10))
        tk.Label(bar, text="Commit as", font=FONTS["label_bold"], fg=COLORS["text_secondary"],
                 bg=COLORS["bg_card"]).pack(side="left", padx=(0, 8))
        seg = tk.Frame(bar, bg=COLORS["border"], padx=1, pady=1)
        seg.pack(side="left")
        for text, value in (("One commit per file", "individual"), ("Single commit", "all")):
            tk.Radiobutton(seg, text=text, value=value, variable=host._gd_commit_mode_var, indicatoron=False,
                           font=FONTS["body_sm"], fg=COLORS["text_primary"], bg=COLORS["bg_input"],
                           selectcolor=COLORS["accent_bg"], activebackground=COLORS["bg_card_hover"],
                           activeforeground=COLORS["text_primary"], relief="flat", bd=0, padx=12, pady=5,
                           cursor="hand2", command=self.render_body).pack(side="left")

        self.gen_btn = ui_kit.button(bar, "✨ Generate message", self.generate, kind="secondary")
        self.gen_btn.pack(side="right")
        self.ai_status = tk.Label(bar, text="", font=FONTS["caption"], fg=COLORS["text_secondary"],
                                  bg=COLORS["bg_card"])
        self.ai_status.pack(side="right", padx=(0, 12))

        # body --------------------------------------------------------------
        self.body = tk.Frame(self, bg=COLORS["bg_card"])
        self.body.pack(fill="x")

        # footer ------------------------------------------------------------
        self.footer = tk.Frame(self, bg=COLORS["bg_card"])
        self.footer.pack(fill="x", pady=(10, 0))
        self._build_footer()

        host._gd_composer = self
        self.render_body(harvest=False)
        self._attach_existing_operation()      # page was rebuilt while a run was active / just finished

    # ── helpers ───────────────────────────────────────────────────────────────
    @property
    def repo(self) -> str:
        return self.host._gd_selected_repo

    def _mode(self) -> str:
        return self.host._gd_commit_mode_var.get()

    def schedule_refresh(self) -> None:
        """Debounced re-render after the file selection changes."""
        if self._refresh_job is not None:
            try:
                self.after_cancel(self._refresh_job)
            except tk.TclError:
                pass
        self._refresh_job = self.after(40, self.render_body)

    def _status_of(self, path: str) -> str:
        for st, p in self.host._gd_changes:
            if p == path:
                return st
        return "M"

    # ── body rendering ────────────────────────────────────────────────────────
    def _harvest(self) -> None:
        """Copy what the user typed into the drafts before widgets are rebuilt."""
        for key, (entry, text) in list(self._fields.items()):
            try:
                data = {"summary": entry.value(), "description": text.value()}
            except tk.TclError:
                continue
            if key == "__all__":
                self.host._gd_unified = data
            else:
                self.host._gd_drafts[key] = data

    def render_body(self, harvest: bool = True) -> None:
        self._refresh_job = None
        if harvest:
            self._harvest()
        self._fields = {}
        for w in self.body.winfo_children():
            w.destroy()

        sel = selected_paths(self.host)
        if not sel:
            tk.Label(self.body, text="Select at least one file in the list above to write its commit message.",
                     font=FONTS["body_sm"], fg=COLORS["text_muted"], bg=COLORS["bg_card"],
                     pady=18).pack(anchor="w")
        elif self._mode() == "individual":
            pages = (len(sel) - 1) // PAGE_SIZE + 1
            self._page = max(0, min(self._page, pages - 1))
            first = self._page * PAGE_SIZE
            tk.Label(self.body, text=f"{len(sel):,} file{'s' if len(sel) != 1 else ''} selected - each gets its own "
                                     "commit with its own Summary and Description.",
                     font=FONTS["caption"], fg=COLORS["text_secondary"], bg=COLORS["bg_card"]).pack(anchor="w",
                                                                                                    pady=(0, 6))
            for path in sel[first:first + PAGE_SIZE]:
                self._file_block(path)
            if pages > 1:
                self._page_bar(first, pages, len(sel))
        else:
            tk.Label(self.body, text=f"All {len(sel)} selected file{'s' if len(sel) != 1 else ''} go into one commit.",
                     font=FONTS["caption"], fg=COLORS["text_secondary"], bg=COLORS["bg_card"]).pack(anchor="w",
                                                                                                    pady=(0, 6))
            self._composer_box(self.body, "__all__", self.host._gd_unified, header=None, height=7)
        self._update_commit_button()

    def _page_bar(self, first: int, pages: int, total: int) -> None:
        def go(page: int) -> None:
            self._harvest()
            self._page = page
            self.render_body(harvest=False)

        row = tk.Frame(self.body, bg=COLORS["bg_card"], pady=4)
        row.pack(fill="x")
        for text, page in (("First", 0), ("Previous", self._page - 1), ("Next", self._page + 1), ("Last", pages - 1)):
            b = ui_kit.button(row, text, lambda p=page: go(p), size="sm")
            if page == self._page or not 0 <= page < pages:
                b.config(state="disabled")
            b.pack(side="left", padx=(0, 6))
        tk.Label(row, text=f"Files {first + 1:,} to {min(first + PAGE_SIZE, total):,} of {total:,}",
                 font=FONTS["caption"], fg=COLORS["text_secondary"], bg=COLORS["bg_card"]).pack(side="left", padx=6)

    def _file_block(self, path: str) -> None:
        block = tk.Frame(self.body, bg=COLORS["bg_card"], highlightthickness=1,
                         highlightbackground=COLORS["border"])
        block.pack(fill="x", pady=(0, 10))
        inner = tk.Frame(block, bg=COLORS["bg_card"], padx=12, pady=10)
        inner.pack(fill="x")

        hdr = tk.Frame(inner, bg=COLORS["bg_card"])
        hdr.pack(fill="x", pady=(0, 8))
        st = self._status_of(path)
        st_col = STATUS_COLORS.get(st, COLORS["text_secondary"])
        tk.Label(hdr, text=f" {st if st != '??' else 'N'} ", font=(FONTS["mono_sm"][0], FONTS["mono_sm"][1], "bold"),
                 fg=st_col, bg=blend(st_col, COLORS["bg_card"], 0.16)).pack(side="left")
        tk.Label(hdr, text=path, font=FONTS["label_bold"], fg=COLORS["text_primary"],
                 bg=COLORS["bg_card"]).pack(side="left", padx=(8, 0))
        try:
            n_iss = len(file_inspector.inspect_file(self.repo, path))
        except Exception:
            n_iss = 0
        if n_iss:
            ui_kit.pill(hdr, f"{n_iss} issue{'s' if n_iss != 1 else ''}", "warning").pack(side="right")

        self._composer_box(inner, path, self.host._gd_drafts.get(path, {}), header=path, height=6)

    def _composer_box(self, parent, key: str, draft: Dict[str, str], header: Optional[str], height: int) -> None:
        """The GitHub-Desktop-like pair of fields: [avatar][Summary (required)] + Description."""
        row = tk.Frame(parent, bg=COLORS["bg_card"])
        row.pack(fill="x")
        self._avatar(row).pack(side="left", padx=(0, 10), anchor="n")

        right = tk.Frame(row, bg=COLORS["bg_card"])
        right.pack(side="left", fill="x", expand=True)

        sum_wrap = tk.Frame(right, bg=COLORS["bg_input"], highlightthickness=1,
                            highlightbackground=COLORS["border"], highlightcolor=COLORS["accent"])
        sum_wrap.pack(fill="x")
        entry = PlaceholderEntry(sum_wrap, "Summary (required)", font=FONTS["body_md"], bg=COLORS["bg_input"],
                                 fg=COLORS["text_primary"], relief="flat", insertbackground=COLORS["text_primary"])
        entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(8, 0))
        counter = tk.Label(sum_wrap, text="0", font=FONTS["caption"], fg=COLORS["text_muted"], bg=COLORS["bg_input"],
                           padx=8)
        counter.pack(side="right")

        def update_counter(_e=None):
            n = len(entry.value())
            counter.config(text=str(n), fg=COLORS["error"] if n > SUMMARY_LIMIT else COLORS["text_muted"])
        entry.bind("<KeyRelease>", update_counter)

        desc_wrap = tk.Frame(right, bg=COLORS["bg_input"], highlightthickness=1,
                             highlightbackground=COLORS["border"], highlightcolor=COLORS["accent"])
        desc_wrap.pack(fill="x", pady=(8, 0))
        text = PlaceholderText(desc_wrap, "Description", font=FONTS["body_sm"], height=height, wrap="word",
                               bg=COLORS["bg_input"], fg=COLORS["text_primary"], relief="flat", padx=8, pady=6,
                               insertbackground=COLORS["text_primary"], undo=True)
        text.pack(fill="x")

        tools = tk.Frame(desc_wrap, bg=COLORS["bg_input"])
        tools.pack(fill="x", padx=4, pady=(0, 3))
        _icon_button(tools, "👤+", lambda k=key: self._add_coauthor(k)).pack(side="left")
        tk.Frame(tools, width=1, bg=COLORS["border"]).pack(side="left", fill="y", pady=3, padx=2)
        _icon_button(tools, "✨", lambda k=key: self.generate(only=None if k == "__all__" else [k])
                     ).pack(side="left")
        tk.Frame(tools, width=1, bg=COLORS["border"]).pack(side="left", fill="y", pady=3, padx=2)
        _icon_button(tools, "⚙", self._open_settings).pack(side="left")

        entry.set_value(draft.get("summary", ""))
        text.set_value(draft.get("description", ""))
        update_counter()
        self._fields[key] = (entry, text)

    def _avatar(self, parent) -> tk.Canvas:
        user = getattr(self.host, "user", {}) or {}
        color = user.get("avatar_color") or COLORS["accent"]
        name = user.get("full_name") or user.get("username") or "?"
        parts = name.split()
        initials = (parts[0][0] + (parts[1][0] if len(parts) > 1 else "")).upper()
        c = tk.Canvas(parent, width=34, height=34, bg=COLORS["bg_card"], highlightthickness=0)
        c.create_oval(2, 2, 32, 32, fill=color, outline="")
        c.create_text(17, 17, text=initials, fill="white", font=("Segoe UI", 10, "bold"))
        return c

    def _add_coauthor(self, key: str) -> None:
        raw = simpledialog.askstring("Add co-author", "Co-author as  Name <email@example.com>:",
                                     parent=self.winfo_toplevel())
        if not raw or "<" not in raw:
            return
        entry, text = self._fields[key]
        current = text.value()
        text.set_value((current + "\n\n" if current else "") + f"Co-authored-by: {raw.strip()}")

    def _open_settings(self) -> None:
        try:
            self.host._nav_to("settings")
        except Exception:
            pass

    # ── footer ────────────────────────────────────────────────────────────────
    def _build_footer(self) -> None:
        host = self.host
        top = tk.Frame(self.footer, bg=COLORS["bg_card"])
        top.pack(fill="x", pady=(0, 8))
        tk.Checkbutton(top, text="Ask me before pushing", variable=host._gd_ask_push_var, font=FONTS["body_sm"],
                       fg=COLORS["text_primary"], bg=COLORS["bg_card"], selectcolor=COLORS["bg_input"],
                       activebackground=COLORS["bg_card"], activeforeground=COLORS["text_primary"]
                       ).pack(side="left")

        self.commit_btn = ui_kit.button(self.footer, "", lambda: self.commit(push=False), kind="primary", size="lg")
        self.commit_btn.config(font=FONTS["label_bold"])
        self.commit_btn.pack(fill="x")

        row = tk.Frame(self.footer, bg=COLORS["bg_card"])
        row.pack(fill="x", pady=(6, 0))
        self.push_commit_btn = ui_kit.button(row, "Commit and push to GitHub", lambda: self.commit(push=True),
                                             kind="secondary")
        self.push_commit_btn.pack(side="left", padx=(0, 8))
        self.push_btn = ui_kit.button(row, "Push existing commits", self.push_only, kind="ghost")
        self.push_btn.pack(side="left")
        self.result_lbl = tk.Label(self.footer, text="", font=FONTS["label_bold"], bg=COLORS["bg_card"],
                                   anchor="w", justify="left", wraplength=760)
        self.result_lbl.pack(fill="x", pady=(8, 0))

    def _update_commit_button(self) -> None:
        sel = selected_paths(self.host)
        branch = commit_engine.current_branch(self.repo) if self.repo else "main"
        if self._mode() == "individual" and len(sel) > 1:
            label = f"Commit {len(sel)} files separately to "
        elif len(sel) > 1:
            label = f"Commit {len(sel)} files to "
        else:
            label = "Commit to "
        self.commit_btn.config(text=f"{label}{branch}")
        state = "normal" if sel and not self._busy else "disabled"
        for b in (self.commit_btn, self.push_commit_btn):
            b.config(state=state)
            ui_kit.refresh_button_state(b)
        if hasattr(self, "push_btn"):
            self.push_btn.config(state="disabled" if self._busy else "normal")

    def _say(self, text: str, color: Optional[str] = None) -> None:
        if self.winfo_exists():
            self.result_lbl.config(text=text, fg=color or COLORS["text_secondary"])

        # AI generation ─────────────────────────────────────────────────────────
    def generate(self, only: Optional[List[str]] = None) -> None:
        sel = selected_paths(self.host)
        files = [f for f in (only or sel) if f in sel] or sel
        if not files:
            messagebox.showinfo("No files selected", "Select at least one modified file first.",
                                parent=self.winfo_toplevel())
            return
        if self._busy:
            return

        # Refresh config dynamically so changes in API keys or provider take effect immediately
        try:
            cfg = load_config()
            user_id = getattr(getattr(self.host, "user", None), "get", lambda k, d=None: None)("id") if hasattr(self.host, "user") else None
            if user_id:
                prefs = db.get_preferences(user_id) or {}
                if prefs.get("ai_provider"):
                    cfg.setdefault("ai", {})["provider"] = prefs["ai_provider"]
                for k in ("openai_api_key", "claude_api_key", "gemini_api_key", "openai_model", "claude_model", "gemini_model", "ai_base_url", "ai_model"):
                    if prefs.get(k):
                        if k == "ai_base_url":
                            cfg.setdefault("ai", {})["base_url"] = prefs[k]
                        elif k == "ai_model":
                            cfg.setdefault("ai", {})["model"] = prefs[k]
                        else:
                            cfg.setdefault("ai", {})[k] = prefs[k]
            self.cfg = cfg
        except Exception:
            pass

        self._harvest()
        self._busy = True
        self._update_commit_button()
        stop = self._stop_model = threading.Event()

        def stop_waiting():
            stop.set()
            self.gen_btn.config(state="disabled")
        self.gen_btn.config(text="Finish without the model", command=stop_waiting)
        self.ai_status.config(text=f"⏳ Reading {len(files)} file diff{'s' if len(files) != 1 else ''}...",
                              fg=COLORS["info"])
        root = self.winfo_toplevel()
        repo = self.repo
        last_shown = [0.0]
        is_full_selection = set(files) == set(sel)

        def progress(i, n, f):
            now = time.monotonic()
            if now - last_shown[0] < 0.1:               # one screen update per file would flood the window
                return
            last_shown[0] = now
            try:
                root.after(0, lambda: self.winfo_exists() and self.ai_status.config(
                    text=f"⏳ Analysing {os.path.basename(f)} ({i + 1}/{n})...", fg=COLORS["info"]))
            except (tk.TclError, RuntimeError):
                pass

        def worker():
            try:
                res = ai_messages.generate_file_comments(self.cfg, repo, files, progress=progress, stop_model=stop)
                err = None
            except Exception as exc:                      # pragma: no cover - defensive
                res, err = None, exc
            try:
                root.after(0, lambda: self._apply_generated(res, err, files, is_full_selection))
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _apply_generated(self, res, err, files: List[str], is_full_selection: bool) -> None:
        self._busy = False
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        self.gen_btn.config(state="normal", text="✨ Generate message", command=self.generate)
        if err or not res:
            self.ai_status.config(text=f"❌ Could not generate: {err}", fg=COLORS["error"])
            self._update_commit_button()
            if hasattr(self.host, "_on_composer_generated") and callable(self.host._on_composer_generated):
                try:
                    self.host._on_composer_generated(self, None, err, files)
                except Exception:
                    pass
            return
        still_selected = set(selected_paths(self.host))
        for f in files:
            if f in still_selected:
                self.host._gd_drafts[f] = {
                    "summary": res["file_comments"].get(f, ""),
                    "description": res["file_descriptions"].get(f, ""),
                }
        if is_full_selection:
            self.host._gd_unified = {"summary": res.get("headline", ""), "description": res.get("description", "")}
        try:
            db.log_event(self.host.user["id"], "ai_generate", repo_name=commit_engine.repo_name(self.repo),
                         files=len(files))
        except Exception:
            pass
        by_model = res.get("model_files", 0)
        how = (f" ({by_model:,} by the model, {len(files) - by_model:,} from the changes)"
               if 0 < by_model < len(files) else "")
        self.ai_status.config(text=f"✔ Written for {len(files):,} file{'s' if len(files) != 1 else ''}{how} - "
                                   "review and edit before committing", fg=COLORS["success"])
        self.render_body(harvest=False)
        if hasattr(self.host, "_on_composer_generated") and callable(self.host._on_composer_generated):
            try:
                self.host._on_composer_generated(self, res, None, files)
            except Exception:
                pass

    # ── commit / push ─────────────────────────────────────────────────────────
    #
    # Every commit/push runs as a git_ops.GitOperation on a worker thread. The UI only
    # starts it and shows an OperationPanel that polls the live snapshot, so the window
    # stays responsive and can never be left on a stale "Committing..." label: the
    # operation always reaches a terminal state, even if the worker raises.

    def _resolve_push_account(self, repo: str, acc: Optional[dict], user_id: int) -> Optional[dict]:
        """Account whose token is used for the push, or None for the system credential helper.

        The repo's assigned account wins. Without one, a token account is only chosen
        automatically when the user has exactly one and the remote points to GitHub.
        """
        if acc and (acc.get("github_token") or "").strip():
            return acc
        remote_url = commit_engine.get_remote_url(repo, commit_engine.default_remote(repo)) or ""
        if remote_url and not commit_engine.parse_github_slug(remote_url):
            return None
        candidates = [a for a in db.get_github_accounts(user_id) if (a.get("github_token") or "").strip()]
        return candidates[0] if len(candidates) == 1 else None

    def _make_push_fn(self, repo: str, account: Optional[dict], user_id: int):
        def push_fn(cancel=None, on_stage=None, on_line=None):
            if account:
                who = account.get("github_username") or account.get("account_name") or "selected account"
                if on_line:
                    on_line("stdout", f"Pushing as GitHub account @{who}")
                result = commit_engine.push_repo_with_account(
                    repo, account, confirmed=True, cancel=cancel, on_stage=on_stage, on_line=on_line)
            else:
                if on_line:
                    on_line("stdout", "No GitHub account assigned: using the system git credentials")
                result = commit_engine.push(repo, confirmed=True, cancel=cancel, on_stage=on_stage, on_line=on_line)
            # No automatic second push: a failed or uncertain push is never retried blindly.
            ok = result.outcome in ("success", "no_remote_update")
            try:
                db.log_event(user_id, "push_ok" if ok else "push_failed", repo_name=commit_engine.repo_name(repo),
                             detail="" if ok else result.message[:200])
            except Exception:
                pass
            return result
        return push_fn

    def commit(self, push: bool) -> None:
        if self._busy:
            return
        host, root = self.host, self.winfo_toplevel()
        repo = self.repo
        if git_ops.active_operation(repo):
            messagebox.showinfo("Already running", "A commit or push is already running for this repository.",
                                parent=root)
            return
        sel = selected_paths(host)
        if not sel:
            messagebox.showwarning("No files selected", "Check at least one file to commit.", parent=root)
            return
        self._harvest()
        mode = self._mode()

        # Summary is required ------------------------------------------------
        if mode == "individual":
            missing = [p for p in sel if not host._gd_drafts.get(p, {}).get("summary", "").strip()]
        else:
            missing = [] if host._gd_unified.get("summary", "").strip() else ["__all__"]
        if missing:
            what = ("This commit has no Summary yet." if mode != "individual" else
                    f"{len(missing):,} of {len(sel):,} files have no Summary yet.")
            if not messagebox.askyesno(
                    "Summary missing",
                    f"{what}\n\nWrite short ones from the changes and continue with the commit?\n\n"
                    "Choose No to write or generate them yourself first.", parent=root):
                if missing[0] in sel:
                    self._page = sel.index(missing[0]) // PAGE_SIZE
                    self.render_body(harvest=False)
                entry = self._fields.get(missing[0], (None, None))[0]
                if entry is not None:
                    entry.focus_set()
                return
        # What will be committed is fixed here; typing after this point changes nothing.
        drafts = {p: dict(host._gd_drafts.get(p, {})) for p in sel}
        unified = dict(host._gd_unified)

        # Lock the buttons immediately so a second click cannot start a second run.
        self._busy = True
        self._update_commit_button()
        self._say("⏳ Checking the selected files...", COLORS["info"])

        # The pre-commit inspection reads every selected file: keep it off the UI thread.
        box: Dict[str, object] = {}

        def inspect_worker():
            try:
                if missing:
                    written = ai_messages.generate_file_comments(
                        self.cfg, repo, missing if mode == "individual" else sel, use_model=False)
                    for p in missing if mode == "individual" else ():
                        drafts[p] = {"summary": written["file_comments"][p],
                                     "description": written["file_descriptions"][p]}
                    if mode != "individual":
                        unified.update(summary=written["headline"], description=unified.get("description")
                                       or written["description"])
            except Exception as exc:                          # noqa: BLE001
                box["unwritten"], box["done"] = exc, True
                return
            try:
                if mode == "individual":
                    box["pairs"] = [(p, ai_messages.compose_commit_message(
                        drafts[p]["summary"], drafts[p].get("description", ""))) for p in sel]
                else:
                    box["message"] = ai_messages.compose_commit_message(
                        unified["summary"], unified.get("description", ""))
                issues = box["issues"] = file_inspector.inspect_files(repo, sel)
                # The commit itself refuses files by this second check, so everything it would refuse
                # has to be in the warning. Otherwise the user could never approve those files.
                for p in commit_core.working_tree_secrets(repo, sel):
                    if not any(i.get("type") in ("secret_leak", "sensitive_file") for i in issues.get(p, [])):
                        issues.setdefault(p, []).insert(0, file_inspector.possible_secret_issue(p))
            except Exception as exc:                          # noqa: BLE001
                box["error"] = exc
            box["done"] = True

        threading.Thread(target=inspect_worker, name="pre-commit-inspect", daemon=True).start()

        def poll():
            try:
                if not self.winfo_exists():
                    return
            except tk.TclError:
                return
            if not box.get("done"):
                self.after(80, poll)
                return
            if "unwritten" in box or not (box.get("pairs") or box.get("message")):
                self._busy = False
                self._update_commit_button()
                self._say("The summaries could not be written, so nothing was committed: "
                          f"{box.get('unwritten') or box.get('error')}", COLORS["error"])
                return
            self._after_inspection(push, sel, box.get("pairs"), box.get("message"), box.get("issues") or {},
                                   box.get("error"))

        self.after(80, poll)

    def _after_inspection(self, push: bool, sel: List[str], pairs, single_msg, issues, inspect_error) -> None:
        host, root, repo = self.host, self.winfo_toplevel(), self.repo
        user_id = host.user["id"]
        repo_name = commit_engine.repo_name(repo)
        if inspect_error:
            # An incomplete check is disclosed and needs a yes; the secret scan that runs
            # right before the commit still blocks secrets either way.
            if not messagebox.askyesno(
                    "File check incomplete",
                    f"The pre-commit file check failed ({inspect_error}), so these files were not inspected "
                    "for bugs or risky code.\n\nSecrets are still checked right before the commit.\n\n"
                    "Commit anyway?", icon="warning", default="no", parent=root):
                self._busy = False
                self._update_commit_button()
                self._say("ℹ Commit cancelled because the file check did not finish.", COLORS["warning"])
                return
            self._say(f"⚠ File check failed ({inspect_error}); you chose to continue.", COLORS["warning"])
        try:
            db.log_scan(user_id, repo, len(sel), file_inspector.summarize_issues(issues))
        except Exception:
            pass
        if issues and not ui.ask_pre_commit_issues_warning(issues, repo_name=repo_name, parent=root, repo_path=repo):
            self._busy = False
            self._update_commit_button()
            self._say("ℹ Commit cancelled so you can fix the reported issues.", COLORS["warning"])
            return

        # The user saw these secret warnings and chose to continue: only these paths may pass
        # the staged-snapshot secret check in git_safety.
        acknowledged = sorted(p for p, found in (issues or {}).items()
                              if any(i.get("type") in ("secret_leak", "sensitive_file") for i in found))

        acc = db.get_repo_account(user_id, repo)
        account = self._resolve_push_account(repo, acc, user_id) if push else None
        if push and host._gd_ask_push_var.get():
            unpushed = commit_engine.get_unpushed_commits(repo)
            if not ui.ask_push_confirmation(repo_name, commit_engine.display_branch(repo), account or acc, unpushed,
                                            parent=root):
                self._busy = False
                self._update_commit_button()
                self._say("ℹ Push cancelled - nothing was committed.", COLORS["warning"])
                return

        secrets = [account["github_token"]] if account and account.get("github_token") else []
        push_fn = self._make_push_fn(repo, account, user_id) if push else None
        message_for = dict(pairs) if pairs is not None else {}
        identity_account = account or acc
        host_user = getattr(host, "user", None)

        def runner(op):
            commit_engine.ensure_author_identity(repo, identity_account, host_user)
            git_ops.run_commit_and_push(op, repo, files=sel, message=single_msg, pairs=pairs, push=push,
                                        push_fn=push_fn, acknowledged_secret_paths=acknowledged)

        def log_results(op):                       # runs on the worker thread; DB only, no widgets
            try:
                if pairs is not None:
                    db.log_commits(user_id, repo, [
                        ((message_for.get(path) or path).splitlines()[0], 1, sha)
                        for path, sha in zip(op.result_files, op.commit_shas)])
                elif op.commit_state == "done":
                    db.log_commit(user_id, repo, (single_msg or "").splitlines()[0], len(sel),
                                  op.commit_shas[0] if op.commit_shas else "")
                if op.commit_state != "done" or op.partial:
                    db.log_commit(user_id, repo, f"FAILED: {op.error}"[:300],
                                  max(0, len(sel) - len(op.result_files)), status="failed")
            except Exception:
                pass

        try:
            op = git_ops.start_operation("commit_push" if push else "commit", repo, runner,
                                         secrets=secrets, on_finish=log_results)
        except git_ops.OperationInProgress as exc:
            self._busy = False
            self._update_commit_button()
            self._say(f"ℹ {exc}", COLORS["warning"])
            return
        self._say("", None)
        self._show_panel(op)

    def push_only(self) -> None:
        if self._busy:
            return
        host, root = self.host, self.winfo_toplevel()
        repo = self.repo
        if git_ops.active_operation(repo):
            messagebox.showinfo("Already running", "A commit or push is already running for this repository.",
                                parent=root)
            return
        repo_name = commit_engine.repo_name(repo)
        user_id = host.user["id"]
        acc = db.get_repo_account(user_id, repo)
        account = self._resolve_push_account(repo, acc, user_id)
        unpushed = commit_engine.get_unpushed_commits(repo)
        if host._gd_ask_push_var.get():
            if not ui.ask_push_confirmation(repo_name, commit_engine.display_branch(repo), account or acc, unpushed,
                                            parent=root):
                self._say("ℹ Push cancelled. Commits remain saved locally.", COLORS["warning"])
                return
        secrets = [account["github_token"]] if account and account.get("github_token") else []
        push_fn = self._make_push_fn(repo, account, user_id)
        self._busy = True
        self._update_commit_button()
        try:
            op = git_ops.start_operation("push", repo, lambda o: git_ops.run_push_only(o, repo, push_fn=push_fn),
                                         secrets=secrets)
        except git_ops.OperationInProgress as exc:
            self._busy = False
            self._update_commit_button()
            self._say(f"ℹ {exc}", COLORS["warning"])
            return
        self._say("", None)
        self._show_panel(op)

    # ── operation panel ───────────────────────────────────────────────────────
    def _show_panel(self, op: "git_ops.GitOperation") -> None:
        old = getattr(self, "panel", None)
        if old is not None:
            try:
                old.destroy()
            except tk.TclError:
                pass
        self._busy = not op.finished
        self.host._gd_last_op = op
        self.panel = OperationPanel(self.footer, op, on_finished=self._op_finished,
                                    on_dismiss=lambda: setattr(self.host, "_gd_last_op", None))
        self.panel.pack(fill="x", pady=(8, 0))
        self._update_commit_button()

    def _attach_existing_operation(self) -> None:
        """After the page is rebuilt, show a run that is still going (or just finished)."""
        op = git_ops.active_operation(self.repo) if self.repo else None
        if op is None:
            last = getattr(self.host, "_gd_last_op", None)
            op = last if last is not None and last.repo == self.repo else None
        if op is not None:
            self._show_panel(op)

    def _op_finished(self, op: "git_ops.GitOperation") -> None:
        """UI-thread hook, called once when the panel sees the operation end."""
        self._busy = False
        if getattr(op, "_ui_handled", False):
            self._update_commit_button()
            return
        op._ui_handled = True
        host = self.host
        for path in op.result_files:
            host._gd_drafts.pop(path, None)
            if path in host._gd_staged_vars:
                host._gd_staged_vars[path].set(False)
        if op.commit_state == "done" and self._mode() != "individual":
            host._gd_unified = {"summary": "", "description": ""}
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        self._update_commit_button()
        self._offer_next_step(op)
        if op.commit_state == "done":
            self.on_done()          # rescan so the file list reflects what was committed

    def _offer_next_step(self, op: "git_ops.GitOperation") -> None:
        """A run that stopped part-way should not leave the user stuck: offer what can still be done."""
        root, wants_push = self.winfo_toplevel(), op.kind == "commit_push"
        refused = [p for p in selected_paths(self.host) if p in op.problems]
        listing = "\n".join(f"  • {p} ({op.problems[p]})" for p in refused[:10])
        if len(refused) > 10:
            listing += f"\n  • and {len(refused) - 10:,} more"
        if op.partial and wants_push and op.push_state == "cancelled" and not op.cancel_event.is_set():
            if messagebox.askyesno(
                    "Push the finished commits?",
                    f"{op.commit_summary}. These files were left out:\n{listing or op.error}\n\n"
                    "Nothing was pushed yet. Push the commits that were made?", parent=root):
                self.push_only()
        elif op.commit_state == "failed" and refused and len(refused) < len(selected_paths(self.host)):
            rest = len(selected_paths(self.host)) - len(refused)
            if messagebox.askyesno(
                    "Commit the other files?",
                    f"Nothing was committed, because these files cannot be committed as they are:\n{listing}\n\n"
                    f"Leave them out and commit the other {rest:,} file{'s' if rest != 1 else ''}?", parent=root):
                for path in refused:
                    self.host._gd_staged_vars[path].set(False)
                self.commit(push=wants_push)
