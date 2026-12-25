"""Reusable Tk widgets that render file_inspector issues with code snippets and fix advice."""
import os
import tkinter as tk
from typing import Any, Dict, List, Optional

from commitmaster.app_styles import COLORS, FONTS
from commitmaster import ui_kit

SEVERITY_STYLE = {
    "error":    ("ERROR",    "#f85149"),
    "security": ("SECURITY", "#f0883e"),
    "warning":  ("WARNING",  "#d29922"),
}


_SEV_TONE = {"error": "error", "security": "error", "warning": "warning"}

CATEGORY_STYLE = {
    "VIRUS / MALWARE THREAT": ("🦠 VIRUS / MALWARE THREAT", "#ffffff", "#b91c1c"),
    "HACKER EXPLOIT VECTOR":  ("🔓 HACKER EXPLOIT VECTOR",  "#ffffff", "#7c3aed"),
    "SECURITY BREACH":        ("🚨 SECURITY BREACH",        "#ffffff", "#c2410c"),
    "CODE QUALITY & SYNTAX":  ("⚠️ CODE QUALITY",          "#ffffff", "#92400e"),
}


def default_palette() -> Dict[str, str]:
    """Palette built from the live app theme (falls back to a dark theme)."""
    try:
        from commitmaster.app_styles import COLORS
        return {
            "bg": COLORS["bg_card"], "bg2": COLORS["bg_medium"], "code_bg": COLORS["bg_input"],
            "text": COLORS["text_primary"], "text2": COLORS["text_secondary"], "muted": COLORS["text_muted"],
            "border": COLORS["border"],
        }
    except Exception:
        return {"bg": "#161b22", "bg2": "#21262d", "code_bg": "#0d1117", "text": "#e6edf3",
                "text2": "#8b949e", "muted": "#6e7681", "border": "#30363d"}


def _copy_to_clipboard(widget: tk.Widget, text: str, button: Optional[tk.Button] = None) -> None:
    try:
        widget.clipboard_clear()
        widget.clipboard_append(text)
        widget.update()
        if button is not None:
            old = button.cget("text")
            button.config(text="✔ Copied")
            button.after(1400, lambda: button.winfo_exists() and button.config(text=old))
    except tk.TclError:
        pass


def save_markdown_report(parent: tk.Widget, issues_by_file: Dict[str, List[Dict[str, Any]]],
                         repo_name: str = "", button: Optional[tk.Button] = None) -> Optional[str]:
    """Generate the vulnerability log as Markdown and let the user save (download) it.

    Nothing is written until the user picks a location. Returns the saved path, or None.
    """
    from tkinter import filedialog, messagebox
    from commitmaster.file_inspector import format_issue_report_markdown, markdown_report_filename
    report_md = format_issue_report_markdown(issues_by_file, repo_name=repo_name)
    downloads = os.path.join(os.path.expanduser("~"), "Downloads")
    try:
        path = filedialog.asksaveasfilename(
            parent=parent.winfo_toplevel(), title="Download Vulnerability Log (Markdown)",
            defaultextension=".md", initialfile=markdown_report_filename(repo_name),
            initialdir=downloads if os.path.isdir(downloads) else os.path.expanduser("~"),
            filetypes=[("Markdown", "*.md"), ("All files", "*.*")])
    except tk.TclError:
        return None
    if not path:
        return None
    try:
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(report_md)
    except OSError as exc:
        messagebox.showerror("Could not save report", f"The Markdown report could not be saved:\n{exc}",
                             parent=parent.winfo_toplevel())
        return None
    if button is not None:
        try:
            old = button.cget("text")
            button.config(text="✔ Saved")
            button.after(1600, lambda: button.winfo_exists() and button.config(text=old))
        except tk.TclError:
            pass
    return path


def issue_to_text(issue: Dict[str, Any]) -> str:
    lines = [f"[{issue.get('severity', '').upper()}] {issue.get('title') or issue.get('message')} "
             f"- {issue.get('file', '')}:{issue.get('line', 1)}"]
    if issue.get("category"):
        lines.append(f"Threat Category: {issue['category']}")
    if issue.get("reference"):
        lines.append(f"Reference: {issue['reference']}")
    if issue.get("context"):
        for c in issue["context"]:
            lines.append(f"  {'>' if c['hit'] else ' '} {c['line']:>4} | {c['text']}")
    elif issue.get("snippet"):
        lines.append(f"  Snippet: {issue['snippet']}")
    if issue.get("explanation"):
        lines.append(f"Why it matters: {issue['explanation']}")
    if issue.get("fix"):
        lines.append(f"How to fix: {issue['fix']}")
    if issue.get("hardening"):
        lines.append(f"Project Hardening:\n{issue['hardening']}")
    return "\n".join(lines)


def build_issue_card(parent: tk.Widget, issue: Dict[str, Any], pal: Optional[Dict[str, str]] = None,
                     repo_path: Optional[str] = None, show_file: bool = True, wrap: int = 640) -> tk.Frame:
    """One issue = header (category, severity, title, location) + code snippet + threat analysis + remediation + hardening."""
    pal = pal or default_palette()
    sev_label, sev_color = SEVERITY_STYLE.get(issue.get("severity", "warning"), SEVERITY_STYLE["warning"])
    line_no = issue.get("line", 1)

    card = tk.Frame(parent, bg=pal["bg2"], highlightthickness=1, highlightbackground=pal["border"])
    inner = tk.Frame(card, bg=pal["bg2"], padx=12, pady=10)
    inner.pack(fill="x")

    # Header ----------------------------------------------------------------
    hdr = tk.Frame(inner, bg=pal["bg2"])
    hdr.pack(fill="x")

    # Category badge if available
    cat = issue.get("category")
    if cat and cat in CATEGORY_STYLE:
        c_label = CATEGORY_STYLE[cat][0]
        ui_kit.pill(hdr, c_label, "error" if "QUALITY" not in cat else "warning").pack(side="left", padx=(0, 6))

    ui_kit.pill(hdr, sev_label, _SEV_TONE.get(issue.get("severity", "warning"), "warning")).pack(side="left")
    title_lbl = tk.Label(hdr, text=issue.get("title") or issue.get("message", ""), fg=pal["text"], bg=pal["bg2"],
                         font=FONTS["label_bold"], anchor="w", justify="left")
    title_lbl.pack(side="left", padx=(8, 0), fill="x", expand=True)
    if issue.get("reference"):
        tk.Label(hdr, text=issue["reference"], fg=pal["muted"], bg=pal["bg2"],
                 font=FONTS["caption"]).pack(side="right")

    loc = f"{issue.get('file', '')}:{line_no}" if show_file else f"Line {line_no}"
    tk.Label(inner, text=f"📍 {loc}", fg=pal["text2"], bg=pal["bg2"], font=("Consolas", 9),
             anchor="w").pack(fill="x", pady=(4, 6))

    # Code snippet ----------------------------------------------------------
    ctx = issue.get("context") or []
    if ctx:
        code = tk.Frame(inner, bg=pal["code_bg"], highlightthickness=1, highlightbackground=pal["border"])
        code.pack(fill="x", pady=(0, 8))
        num_w = max(len(str(c["line"])) for c in ctx)
        for c in ctx:
            hit = c["hit"]
            bg = COLORS["error_bg"] if hit else pal["code_bg"]
            fg = COLORS["text_primary"] if hit else pal["text2"]
            row = tk.Frame(code, bg=bg)
            row.pack(fill="x")
            tk.Label(row, text=("▶" if hit else " "), fg=sev_color, bg=bg,
                     font=("Consolas", 9, "bold"), width=2).pack(side="left")
            tk.Label(row, text=str(c["line"]).rjust(num_w), fg=pal["muted"] if not hit else COLORS["error"],
                     bg=bg, font=("Consolas", 9)).pack(side="left", padx=(0, 8))
            tk.Label(row, text=c["text"] if c["text"].strip() else " ", fg=fg, bg=bg,
                     font=("Consolas", 9), anchor="w", justify="left").pack(side="left", fill="x", expand=True)
    elif issue.get("snippet"):
        code = tk.Frame(inner, bg=pal["code_bg"], padx=8, pady=4,
                        highlightthickness=1, highlightbackground=pal["border"])
        code.pack(fill="x", pady=(0, 8))
        tk.Label(code, text=issue["snippet"], fg=COLORS["text_primary"], bg=pal["code_bg"], font=("Consolas", 9),
                  anchor="w", justify="left").pack(fill="x")

    # Explanation / Threat Analysis -----------------------------------------
    if issue.get("explanation"):
        tk.Label(inner, text="Why it matters", fg=pal["text"], bg=pal["bg2"],
                 font=FONTS["label_bold"], anchor="w").pack(fill="x")
        tk.Label(inner, text=issue["explanation"], fg=pal["text2"], bg=pal["bg2"], font=("Segoe UI", 9),
                 wraplength=wrap, justify="left", anchor="w").pack(fill="x", pady=(1, 8))

    # Fix / Remediation -----------------------------------------------------
    if issue.get("fix"):
        fix_box = tk.Frame(inner, bg=COLORS["success_bg"], highlightthickness=1, highlightbackground=COLORS["success_border"])
        fix_box.pack(fill="x")
        fb = tk.Frame(fix_box, bg=COLORS["success_bg"], padx=10, pady=8)
        fb.pack(fill="x")
        tk.Label(fb, text="How to fix", fg=COLORS["success"], bg=COLORS["success_bg"],
                 font=FONTS["label_bold"], anchor="w").pack(fill="x")
        tk.Label(fb, text=issue["fix"], fg=COLORS["text_primary"], bg=COLORS["success_bg"],
                 font=("Consolas", 9) if "\n" in issue["fix"] and "    " in issue["fix"] else ("Segoe UI", 9),
                 wraplength=wrap - 20, justify="left", anchor="w").pack(fill="x", pady=(2, 0))

    # Project Hardening Suggestions ----------------------------------------
    if issue.get("hardening"):
        h_box = tk.Frame(inner, bg=COLORS["info_bg"], highlightthickness=1, highlightbackground=COLORS["info_border"])
        h_box.pack(fill="x", pady=(8, 0))
        hb = tk.Frame(h_box, bg=COLORS["info_bg"], padx=10, pady=8)
        hb.pack(fill="x")
        tk.Label(hb, text="Harden the project", fg=COLORS["info"], bg=COLORS["info_bg"],
                 font=FONTS["label_bold"], anchor="w").pack(fill="x")
        tk.Label(hb, text=issue["hardening"], fg=COLORS["text_primary"], bg=COLORS["info_bg"], font=("Segoe UI", 9),
                 wraplength=wrap - 20, justify="left", anchor="w").pack(fill="x", pady=(2, 0))

    # Actions ---------------------------------------------------------------
    actions = tk.Frame(inner, bg=pal["bg2"])
    actions.pack(fill="x", pady=(8, 0))
    copy_btn = ui_kit.button(actions, "Copy details", kind="secondary", size="sm")
    copy_btn.config(command=lambda: _copy_to_clipboard(copy_btn, issue_to_text(issue), copy_btn))
    copy_btn.pack(side="left")
    if repo_path and issue.get("file"):
        full = os.path.join(repo_path, issue["file"])
        if os.path.exists(full):
            def _open():
                try:
                    os.startfile(full)  # type: ignore[attr-defined]
                except Exception:
                    pass
            ui_kit.button(actions, "Open file", _open, kind="secondary", size="sm").pack(side="left", padx=(6, 0))
    tk.Label(actions, text="Intentional? add  # nosec  to the line to silence it.", fg=pal["muted"],
             bg=pal["bg2"], font=("Segoe UI", 8)).pack(side="right")
    return card


def build_issue_list(parent: tk.Widget, issues: List[Dict[str, Any]], pal: Optional[Dict[str, str]] = None,
                     repo_path: Optional[str] = None, show_file: bool = True, wrap: int = 640) -> None:
    for issue in issues:
        build_issue_card(parent, issue, pal, repo_path, show_file, wrap).pack(fill="x", pady=(0, 8))


MAX_DETAILED_FILES = 40


def split_for_display(issues_by_file: Dict[str, List[Dict[str, Any]]]):
    """(files shown as full cards, files listed by name): security findings first, nothing left out."""
    def rank(item) -> int:
        return min(({"security": 0, "error": 1}.get(i.get("severity"), 2) for i in item[1]), default=2)
    ordered = sorted(issues_by_file.items(), key=rank)
    return ordered[:MAX_DETAILED_FILES], ordered[MAX_DETAILED_FILES:]


def build_remaining_list(parent: tk.Widget, listed, pal: Dict[str, str]) -> tk.Frame:
    """Every further file with its findings, one per line, in a scrolling box."""
    wrap = tk.Frame(parent, bg=pal["bg"])
    tk.Label(wrap, text=f"{len(listed):,} more files with findings", font=FONTS["label_bold"], fg=pal["text"],
             bg=pal["bg"]).pack(anchor="w", pady=(0, 4))
    box = tk.Frame(wrap, bg=pal["bg"])
    box.pack(fill="x")
    text = tk.Text(box, height=min(12, len(listed)), wrap="none", font=FONTS["mono_sm"], bg=pal["code_bg"],
                   fg=pal["text"], relief="flat", padx=8, pady=6)
    bar = ui_kit.scrollbar(box, "vertical", text.yview)
    text.configure(yscrollcommand=bar.set)
    bar.pack(side="right", fill="y")
    text.pack(side="left", fill="x", expand=True)
    text.insert("1.0", "\n".join(f"{path}: " + "; ".join(sorted({i.get("title") or i.get("type") or "finding"
                                                                 for i in issues})) for path, issues in listed))
    text.config(state="disabled")
    return wrap


def build_issues_panel(parent: tk.Widget, issues_by_file: Dict[str, List[Dict[str, Any]]],
                       repo_path: Optional[str] = None, bg: Optional[str] = None) -> Optional[tk.Frame]:
    """
    Compact banner ("N issues in M files") with a 'Show details' toggle that expands into full
    issue cards (code snippet, why, how to fix, hardening). Returns None when there is nothing to show.
    """
    if not issues_by_file:
        return None
    from commitmaster.file_inspector import summarize_issues
    pal = default_palette()
    s = summarize_issues(issues_by_file)
    wrap = tk.Frame(parent, bg=pal["bg"])

    tone = "error" if (s.get("errors") or s.get("security") or s.get("security_breaches")
                       or s.get("virus_threats") or s.get("exploit_vectors")) else "warning"
    bar = tk.Frame(wrap, bg=COLORS[f"{tone}_bg"], padx=12, pady=8, highlightthickness=1,
                   highlightbackground=COLORS[f"{tone}_border"])
    bar.pack(fill="x")
    parts = []
    if s.get("virus_threats"):
        parts.append(f"🦠 {s['virus_threats']} virus/malware")
    if s.get("exploit_vectors"):
        parts.append(f"🔓 {s['exploit_vectors']} exploit vector{'s' if s['exploit_vectors'] != 1 else ''}")
    if s.get("security_breaches"):
        parts.append(f"🚨 {s['security_breaches']} breach{'es' if s['security_breaches'] != 1 else ''}")
    if s.get("security") and not (s.get("virus_threats") or s.get("exploit_vectors") or s.get("security_breaches")):
        parts.append(f"🛡 {s['security']} security")
    if s.get("errors"):
        parts.append(f"❌ {s['errors']} error{'s' if s['errors'] != 1 else ''}")
    if s.get("warnings"):
        parts.append(f"⚠ {s['warnings']} warning{'s' if s['warnings'] != 1 else ''}")
    summary_lbl = tk.Label(bar, text=f"Pre-commit scan: {'  ·  '.join(parts)}  in {len(issues_by_file)} file"
                                     f"{'s' if len(issues_by_file) != 1 else ''}",
                           font=FONTS["label_bold"], fg=COLORS[tone], bg=COLORS[f"{tone}_bg"],
                           anchor="w", justify="left")


    details = tk.Frame(wrap, bg=pal["bg"])
    state = {"open": False}

    def _copy_vulnerability_log(btn_widget):
        from commitmaster.file_inspector import format_issue_report
        repo_name = os.path.basename(repo_path) if repo_path else ""
        report_text = format_issue_report(issues_by_file, repo_name=repo_name)
        _copy_to_clipboard(btn_widget, report_text, btn_widget)

    toggle = ui_kit.button(bar, "Show details ▾", kind="secondary", size="sm")

    copy_btn = ui_kit.button(bar, "Copy log", lambda: _copy_vulnerability_log(copy_btn),
                             kind="secondary", size="sm")
    copy_btn.pack(side="right", padx=(0, 8))

    md_btn = ui_kit.button(bar, "⬇ Download Markdown", lambda: save_markdown_report(
                               bar, issues_by_file, os.path.basename(repo_path) if repo_path else "", md_btn),
                           kind="secondary", size="sm")
    md_btn.pack(side="right", padx=(0, 8))

    def _toggle():
        if state["open"]:
            details.pack_forget()
            toggle.config(text="Show details ▾")
        else:
            if not details.winfo_children():
                det_top = tk.Frame(details, bg=pal["bg"])
                det_top.pack(fill="x", pady=(6, 2))
                tk.Label(det_top, text="Findings",
                         font=FONTS["heading_sm"], fg=pal["text"], bg=pal["bg"]).pack(side="left")
                det_copy = ui_kit.button(det_top, "Copy log", lambda: _copy_vulnerability_log(det_copy),
                                         kind="secondary", size="sm")
                det_copy.pack(side="right")
                det_md = ui_kit.button(det_top, "⬇ Download Markdown", lambda: save_markdown_report(
                                           det_top, issues_by_file,
                                           os.path.basename(repo_path) if repo_path else "", det_md),
                                       kind="secondary", size="sm")
                det_md.pack(side="right", padx=(0, 6))

                shown, listed = split_for_display(issues_by_file)
                for path, issues in shown:
                    tk.Label(details, text=path, fg=pal["text"], bg=pal["bg"],
                             font=FONTS["mono"]).pack(anchor="w", pady=(12, 6))
                    build_issue_list(details, issues, pal, repo_path, show_file=False, wrap=760)
                if listed:
                    build_remaining_list(details, listed, pal).pack(fill="x", pady=(12, 0))
            details.pack(fill="x", pady=(6, 0))
            toggle.config(text="Hide details ▴")
        state["open"] = not state["open"]

    toggle.config(command=_toggle)
    toggle.pack(side="right")
    # Packed last so the buttons keep their size and the summary wraps instead.
    summary_lbl.pack(side="left", fill="x", expand=True)
    ui_kit.wrap_label(summary_lbl)
    return wrap
