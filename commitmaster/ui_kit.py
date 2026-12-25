"""CommitMaster — shared widget factories.

One visual vocabulary for every screen, taken from the sign-in screen:
flat cards with a 1px border, a single accent for the primary action and the
current selection, status shown as tinted pills, and quiet secondary buttons.

Everything reads the live tokens in ``app_styles`` when it is called, so a
theme or accent change followed by a rebuild restyles the whole app.
Purely presentational: nothing here runs Git, network or model work.
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Callable, Optional

from commitmaster.app_styles import COLORS, FONTS, SPACE, blend, readable_on

# ── Buttons ───────────────────────────────────────────────────────────────────

_SIZES = {
    "sm": (10, 4, "caption_bold"),
    "md": (14, 7, "label_bold"),
    "lg": (18, 10, "heading_sm"),
}


def _font(key: str):
    if key == "caption_bold":
        f = FONTS["caption"]
        return (f[0], f[1], "bold")
    return FONTS[key]


def button_colors(kind: str, parent_bg: Optional[str] = None) -> dict:
    """bg / fg / hover / press / border for a button kind."""
    base = parent_bg or COLORS["bg_card"]
    if kind == "primary":
        return {"bg": COLORS["accent"], "fg": COLORS["text_on_accent"],
                "hover": COLORS["accent_hover"], "press": COLORS["accent_dark"],
                "border": COLORS["accent"]}
    if kind == "danger":
        return {"bg": COLORS["error_bg"], "fg": COLORS["error"],
                "hover": blend(COLORS["error"], COLORS["bg_card"], 0.24),
                "press": blend(COLORS["error"], COLORS["bg_card"], 0.32),
                "border": COLORS["error_border"]}
    if kind == "danger_solid":
        return {"bg": COLORS["error"], "fg": readable_on(COLORS["error"]),
                "hover": blend("#ffffff", COLORS["error"], 0.12),
                "press": blend("#000000", COLORS["error"], 0.15),
                "border": COLORS["error"]}
    if kind == "ghost":
        return {"bg": base, "fg": COLORS["text_secondary"],
                "hover": COLORS["bg_card_hover"], "press": COLORS["bg_medium"],
                "border": base}
    if kind == "link":
        return {"bg": base, "fg": COLORS["accent"], "hover": base, "press": base, "border": base}
    # secondary
    return {"bg": COLORS["bg_medium"], "fg": COLORS["text_primary"],
            "hover": COLORS["bg_card_hover"], "press": COLORS["border"],
            "border": COLORS["border"]}


def style_button(btn: tk.Button, kind: str = "secondary", size: Optional[str] = "md",
                 parent_bg: Optional[str] = None) -> tk.Button:
    """Give an existing tk.Button the shared look, hover and focus ring."""
    if parent_bg is None:
        try:
            parent_bg = btn.master.cget("bg")
        except Exception:
            parent_bg = None
    c = button_colors(kind, parent_bg)
    opts = dict(bg=c["bg"], fg=c["fg"], activebackground=c["press"], activeforeground=c["fg"],
                disabledforeground=COLORS["text_muted"], relief="flat", bd=0, cursor="hand2",
                highlightthickness=1, highlightbackground=c["border"], highlightcolor=COLORS["accent"],
                takefocus=1)
    if size:
        padx, pady, font_key = _SIZES.get(size, _SIZES["md"])
        opts.update(padx=padx, pady=pady, font=_font(font_key))
    if kind == "link":
        f = opts.get("font") or FONTS["label"]
        opts.update(highlightthickness=0, padx=2, pady=0, font=(f[0], f[1], "underline"))
    btn.config(**opts)

    def enter(_e):
        if str(btn.cget("state")) != "disabled":
            btn.config(bg=c["hover"])

    def leave(_e):
        refresh_button_state(btn)

    btn.bind("<Enter>", enter, add="+")
    btn.bind("<Leave>", leave, add="+")
    btn.bind("<Return>", lambda e: btn.invoke(), add="+")
    btn._cm_kind = kind  # type: ignore[attr-defined]
    btn._cm_colors = c  # type: ignore[attr-defined]
    refresh_button_state(btn)
    return btn


def refresh_button_state(btn: tk.Button) -> None:
    """Show a disabled button as a quiet surface instead of a dimmed accent slab."""
    c = getattr(btn, "_cm_colors", None)
    if not c:
        return
    try:
        if str(btn.cget("state")) == "disabled" and getattr(btn, "_cm_kind", "") in ("primary", "danger_solid"):
            btn.config(bg=COLORS["bg_medium"], highlightbackground=COLORS["border"])
        else:
            btn.config(bg=c["bg"], highlightbackground=c["border"])
    except tk.TclError:
        pass


def button(parent: tk.Widget, text: str, command: Optional[Callable] = None,
           kind: str = "secondary", size: str = "md", **kw) -> tk.Button:
    """A flat button: kind is primary, secondary, ghost, danger, danger_solid or link."""
    btn = tk.Button(parent, text=text, command=command, **kw)
    return style_button(btn, kind, size)


# ── Surfaces ──────────────────────────────────────────────────────────────────

def card(parent: tk.Widget, bg: Optional[str] = None, **kw) -> tk.Frame:
    """A flat surface with a 1px border, like the sign-in card."""
    return tk.Frame(parent, bg=bg or COLORS["bg_card"], highlightthickness=1,
                    highlightbackground=COLORS["border"], bd=0, **kw)


def divider(parent: tk.Widget, **pack) -> tk.Frame:
    line = tk.Frame(parent, height=1, bg=COLORS["border"])
    line.pack(fill="x", **pack)
    return line


def tone_colors(tone: str) -> tuple:
    """(background, foreground) for a status tone."""
    if tone == "accent":
        return COLORS["accent_bg"], COLORS["accent"]
    if tone == "danger":
        tone = "error"
    if tone in ("success", "warning", "error", "info", "admin"):
        return COLORS[f"{tone}_bg"], COLORS[tone]
    return COLORS["bg_medium"], COLORS["text_secondary"]


def pill(parent: tk.Widget, text: str, tone: str = "neutral", **kw) -> tk.Label:
    """A small tinted status label."""
    bg, fg = tone_colors(tone)
    f = FONTS["caption"]
    return tk.Label(parent, text=text, bg=bg, fg=fg, font=(f[0], f[1], "bold"),
                    padx=8, pady=2, **kw)


def page_header(parent: tk.Widget, title: str, subtitle: str = "",
                actions_fn: Optional[Callable[[tk.Frame], None]] = None,
                bg: Optional[str] = None) -> tk.Frame:
    """Page title + one-line description on the page itself, actions on the right."""
    bg = bg or COLORS["bg_dark"]
    box = tk.Frame(parent, bg=bg)
    box.pack(fill="x", pady=(0, SPACE["xl"]))
    row = tk.Frame(box, bg=bg)
    row.pack(fill="x")
    tk.Label(row, text=title, font=FONTS["display"], fg=COLORS["text_primary"], bg=bg,
             anchor="w").pack(side="left")
    if actions_fn:
        actions_fn(row)
    if subtitle:
        sub = tk.Label(box, text=subtitle, font=FONTS["body_sm"], fg=COLORS["text_secondary"],
                       bg=bg, anchor="w", justify="left")
        sub.pack(fill="x", pady=(SPACE["xs"], 0))
        wrap_label(sub)
    return box


def section_title(parent: tk.Widget, text: str, bg: Optional[str] = None,
                  pady=(SPACE["xl"], SPACE["sm"])) -> tk.Label:
    """A sentence-case section heading (no all-caps kicker labels)."""
    bg = bg or COLORS["bg_dark"]
    lbl = tk.Label(parent, text=text, font=FONTS["heading_sm"], fg=COLORS["text_primary"],
                   bg=bg, anchor="w")
    lbl.pack(fill="x", pady=pady)
    return lbl


def wrap_label(label: tk.Label, margin: int = 8) -> tk.Label:
    """Rewrap a label's text when its width changes so long text never clips."""
    def on_conf(e):
        w = max(120, e.width - margin)
        try:
            current = int(float(label.cget("wraplength") or 0))
        except (tk.TclError, ValueError):
            current = 0
        if abs(current - w) > 4:
            label.config(wraplength=w)
    label.bind("<Configure>", on_conf, add="+")
    return label


# ── Inputs ────────────────────────────────────────────────────────────────────

def entry_options() -> dict:
    """tk.Entry options matching the sign-in fields."""
    return dict(font=FONTS["body_md"], bg=COLORS["bg_input"], fg=COLORS["text_primary"],
                insertbackground=COLORS["accent"], insertwidth=2, relief="flat", bd=0,
                highlightthickness=1, highlightbackground=COLORS["border"],
                highlightcolor=COLORS["accent"], selectbackground=COLORS["accent_border"],
                selectforeground=COLORS["text_primary"], disabledbackground=COLORS["bg_medium"],
                readonlybackground=COLORS["bg_input"])


def entry(parent: tk.Widget, **kw) -> tk.Entry:
    opts = entry_options()
    opts.update(kw)
    return tk.Entry(parent, **opts)


# ── Scrollbars and app-wide defaults ─────────────────────────────────────────

SCROLL_V = "CM.Vertical.TScrollbar"
SCROLL_H = "CM.Horizontal.TScrollbar"


def scrollbar(parent: tk.Widget, orient: str = "vertical", command=None) -> ttk.Scrollbar:
    """A slim scrollbar in the theme colours (native tk scrollbars ignore colours on Windows)."""
    style = SCROLL_V if orient == "vertical" else SCROLL_H
    sb = ttk.Scrollbar(parent, orient=orient, style=style)
    if command is not None:
        sb.configure(command=command)
    return sb


_interpreters: list = []


def new_root() -> tk.Tk:
    """tk.Tk(), except that its interpreter stays alive until the program ends.

    The app opens several main windows in a row (setup, sign-in, workspace). When a closed one was
    garbage-collected while a background thread happened to be running, Tcl ended the whole
    program without a message ("async handler deleted by the wrong thread").
    """
    root = tk.Tk()
    _interpreters.append(root.tk)
    return root


def install_theme(root: tk.Misc) -> None:
    """Apply app-wide defaults and ttk styles to a Tk root. Safe to call repeatedly."""
    sel_bg = COLORS["accent_border"]
    for pattern, value in (
        ("*Label.justify", "left"),
        ("*selectBackground", sel_bg),
        ("*selectForeground", COLORS["text_primary"]),
        ("*insertBackground", COLORS["accent"]),
        ("*Listbox.background", COLORS["bg_input"]),
        ("*Listbox.foreground", COLORS["text_primary"]),
        ("*Listbox.relief", "flat"),
        ("*Listbox.highlightThickness", 1),
        ("*Listbox.highlightBackground", COLORS["border"]),
        ("*Menu.background", COLORS["bg_card"]),
        ("*Menu.foreground", COLORS["text_primary"]),
        ("*Menu.activeBackground", COLORS["bg_card_hover"]),
        ("*Menu.activeForeground", COLORS["text_primary"]),
        ("*Menu.relief", "flat"),
        ("*TCombobox*Listbox.background", COLORS["bg_input"]),
        ("*TCombobox*Listbox.foreground", COLORS["text_primary"]),
        ("*TCombobox*Listbox.selectBackground", sel_bg),
    ):
        try:
            root.option_add(pattern, value)
        except tk.TclError:
            pass

    try:
        style = ttk.Style(root)
        if style.theme_use() != "clam":
            style.theme_use("clam")
    except tk.TclError:
        return

    trough = COLORS["bg_dark"]
    thumb = COLORS["border_strong"]
    thumb_hover = blend(COLORS["text_muted"], thumb, 0.5)
    for name, orient in ((SCROLL_V, "Vertical"), (SCROLL_H, "Horizontal")):
        style.layout(name, [(f"{orient}.Scrollbar.trough", {
            "sticky": "ns" if orient == "Vertical" else "ew",
            "children": [(f"{orient}.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})],
        })])
        style.configure(name, troughcolor=trough, background=thumb, bordercolor=trough,
                        lightcolor=thumb, darkcolor=thumb, relief="flat", borderwidth=0,
                        gripcount=0, arrowsize=10, width=10)
        style.map(name, background=[("pressed", COLORS["text_muted"]), ("active", thumb_hover)],
                  lightcolor=[("active", thumb_hover)], darkcolor=[("active", thumb_hover)])

    style.configure("TCombobox", fieldbackground=COLORS["bg_input"], background=COLORS["bg_medium"],
                    foreground=COLORS["text_primary"], arrowcolor=COLORS["text_secondary"],
                    bordercolor=COLORS["border"], lightcolor=COLORS["bg_input"],
                    darkcolor=COLORS["bg_input"], selectbackground=COLORS["bg_input"],
                    selectforeground=COLORS["text_primary"], padding=6)
    style.map("TCombobox",
              fieldbackground=[("readonly", COLORS["bg_input"]), ("disabled", COLORS["bg_medium"])],
              foreground=[("disabled", COLORS["text_muted"])],
              bordercolor=[("focus", COLORS["accent"])],
              background=[("active", COLORS["bg_card_hover"])])
    for bar in ("Horizontal.TProgressbar", "CM.Horizontal.TProgressbar"):
        style.configure(bar, troughcolor=COLORS["bg_input"], background=COLORS["accent"],
                        bordercolor=COLORS["border"], lightcolor=COLORS["accent"],
                        darkcolor=COLORS["accent"], thickness=6)


# ── Selectors ─────────────────────────────────────────────────────────────────

def _style_option_menu(om: tk.OptionMenu) -> None:
    try:
        if not om.winfo_exists():
            return
        om.config(font=FONTS["body_sm"], bg=COLORS["bg_medium"], fg=COLORS["text_primary"],
                  activebackground=COLORS["bg_card_hover"], activeforeground=COLORS["text_primary"],
                  relief="flat", bd=0, indicatoron=0, padx=10, pady=5, anchor="w",
                  highlightthickness=1, highlightbackground=COLORS["border"],
                  highlightcolor=COLORS["accent"], cursor="hand2", takefocus=1)
        om["menu"].config(bg=COLORS["bg_card"], fg=COLORS["text_primary"], font=FONTS["body_sm"],
                          activebackground=COLORS["accent_bg"], activeforeground=COLORS["text_primary"],
                          relief="flat", bd=0)
    except tk.TclError:
        pass


def option_menu(parent: tk.Widget, variable: tk.Variable, value, *values, **kw) -> tk.OptionMenu:
    """tk.OptionMenu in the shared style. The style is applied again once the
    caller's own .config() has run, so every selector looks the same."""
    om = tk.OptionMenu(parent, variable, value, *values, **kw)
    _style_option_menu(om)
    om.after_idle(lambda: _style_option_menu(om))
    return om


def repo_choice_labels(paths, name_fn) -> "dict":
    """Short, unique selector labels for repository paths: the repository name,
    plus its parent folder only when two repositories share a name."""
    import os
    names = [name_fn(p) for p in paths]
    labels = {}
    for p, n in zip(paths, names):
        label = n
        if names.count(n) > 1:
            parent = os.path.basename(os.path.dirname(os.path.normpath(p))) or p
            label = f"{n}  ·  {parent}"
        base, i = label, 2
        while label in labels:
            label = f"{base} ({i})"
            i += 1
        labels[label] = p
    return labels


# ── Layout safety ─────────────────────────────────────────────────────────────

def keep_side_controls_visible(widget: tk.Misc) -> int:
    """Give right-packed controls priority over a left-packed, expanding sibling.

    Tk hands out space in packing order, so a long label packed first with
    expand=True can push buttons packed after it off the edge of the window.
    Moving those controls ahead of the expanding sibling changes nothing on a
    wide window and keeps them visible on a narrow one. Returns the moves made.
    """
    moved = 0
    stack = [widget]
    while stack:
        w = stack.pop()
        try:
            slaves = w.pack_slaves()
            children = w.winfo_children()
        except tk.TclError:
            continue
        expander = None
        late_right = []
        for s in slaves:
            try:
                info = s.pack_info()
            except tk.TclError:
                continue
            side = str(info.get("side"))
            if expander is None and side == "left" and str(info.get("expand")) in ("1", "True", "true"):
                expander = s
            elif expander is not None and side == "right":
                late_right.append(s)
        for s in late_right:
            try:
                s.pack_configure(before=expander)
                moved += 1
            except tk.TclError:
                pass
        stack.extend(children)
    return moved
