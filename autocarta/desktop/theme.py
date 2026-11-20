"""Tema visual editorial y utilidades de ergonomia para AutoCarta Portable.

Paleta calida de estudio de diseno sobre ``ttk`` (tema ``clam``) con soporte
HiDPI en Windows. Sin dependencias externas ni modulos de red.
"""
from __future__ import annotations

import sys
import tkinter as tk
from tkinter import ttk

PALETTE = {
    "bg": "#F6F4EF",
    "surface": "#FFFFFF",
    "surface_alt": "#FAF8F4",
    "border": "#E4DFD6",
    "border_strong": "#D2C9BA",
    "header": "#1F1B18",
    "header_fg": "#FAF7F2",
    "header_muted": "#C7BEB4",
    "header_btn": "#332C27",
    "header_btn_hover": "#463D37",
    "accent": "#D48A3B",
    "primary": "#B85D19",
    "primary_hover": "#9B4B11",
    "primary_disabled": "#D9C3B0",
    "primary_fg": "#FFFFFF",
    "secondary": "#EFECE6",
    "secondary_hover": "#E3DDD3",
    "secondary_fg": "#2B2520",
    "danger_bg": "#FDF0EE",
    "danger_hover": "#F9DDD9",
    "danger_fg": "#B42318",
    "danger_border": "#F3C6C0",
    "success_bg": "#E6F4EC",
    "success_fg": "#146C43",
    "warning_bg": "#FFF8EB",
    "warning_fg": "#B54708",
    "info_bg": "#EEF4FF",
    "info_fg": "#1D4ED8",
    "neutral_bg": "#EEF0F3",
    "neutral_fg": "#667085",
    "tab_inactive": "#EBE7DF",
    "heading_bg": "#F3EFE8",
    "heading_hover": "#E9E3D8",
    "selection_bg": "#F2E4D5",
    "selection_fg": "#1F1B18",
    "text": "#1F1B18",
    "text_muted": "#6E655E",
    "text_disabled": "#9E958D",
    "lightbox_bg": "#262320",
    "lightbox_fg": "#D6CFC7",
}

FONTS = {
    "title": ("Segoe UI", 15, "bold"),
    "subtitle": ("Segoe UI", 9),
    "section": ("Segoe UI", 10, "bold"),
    "body": ("Segoe UI", 9),
    "body_bold": ("Segoe UI", 9, "bold"),
    "small": ("Segoe UI", 8),
    "kpi_value": ("Segoe UI", 18, "bold"),
    "kpi_small": ("Segoe UI", 13, "bold"),
    "kpi_label": ("Segoe UI", 8, "bold"),
    "tab": ("Segoe UI", 10, "bold"),
    "tree": ("Segoe UI", 9),
    "tree_heading": ("Segoe UI", 9, "bold"),
}


def enable_hidpi_awareness() -> None:
    """Activa escalado nitido en pantallas HiDPI de Windows sin fallar en otros SO."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        shcore = getattr(ctypes.windll, "shcore", None)
        if shcore is not None:
            shcore.SetProcessDpiAwareness(1)
            return
        user32 = getattr(ctypes.windll, "user32", None)
        if user32 is not None:
            user32.SetProcessDPIAware()
    except Exception:
        pass


def apply_theme(root: tk.Misc) -> ttk.Style:
    """Configura estilos ``ttk`` con identidad editorial calida y moderna."""
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    p = PALETTE
    style.configure(".", background=p["bg"], foreground=p["text"], font=FONTS["body"])
    style.configure("TFrame", background=p["bg"])
    style.configure("Card.TFrame", background=p["surface"])
    style.configure("Muted.TFrame", background=p["surface_alt"])

    style.configure("TLabel", background=p["bg"], foreground=p["text"], font=FONTS["body"])
    style.configure("Card.TLabel", background=p["surface"], foreground=p["text"], font=FONTS["body"])
    style.configure("CardMuted.TLabel", background=p["surface"], foreground=p["text_muted"], font=FONTS["small"])
    style.configure("Muted.TLabel", background=p["bg"], foreground=p["text_muted"], font=FONTS["small"])
    style.configure("Section.TLabel", background=p["surface"], foreground=p["text"], font=FONTS["section"])

    style.configure("Header.TLabel", background=p["header"], foreground=p["header_fg"], font=FONTS["title"])
    style.configure("HeaderSub.TLabel", background=p["header"], foreground=p["header_muted"], font=FONTS["subtitle"])
    style.configure(
        "Badge.TLabel",
        background=p["success_bg"],
        foreground=p["success_fg"],
        font=("Segoe UI", 9, "bold"),
        padding=(10, 4),
    )
    style.configure(
        "Safety.TLabel",
        background=p["success_bg"],
        foreground=p["success_fg"],
        font=("Segoe UI", 8, "bold"),
        padding=(10, 4),
    )

    # Notebook / Pestanas
    style.configure(
        "TNotebook",
        background=p["bg"],
        borderwidth=0,
        tabmargins=(2, 4, 2, 0),
    )
    style.configure(
        "TNotebook.Tab",
        background=p["tab_inactive"],
        foreground=p["text_muted"],
        padding=(16, 8),
        font=("Segoe UI", 10),
        borderwidth=0,
        focuscolor=p["bg"],
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", p["surface"]), ("active", p["secondary_hover"])],
        foreground=[("selected", p["text"]), ("active", p["text"])],
        font=[("selected", FONTS["tab"])],
    )

    # Treeview
    style.configure(
        "Treeview",
        background=p["surface"],
        fieldbackground=p["surface"],
        foreground=p["text"],
        rowheight=30,
        font=FONTS["tree"],
        bordercolor=p["border"],
        lightcolor=p["border"],
        darkcolor=p["border"],
        borderwidth=1,
        relief="flat",
    )
    style.map(
        "Treeview",
        background=[("selected", p["selection_bg"])],
        foreground=[("selected", p["selection_fg"])],
    )
    style.configure(
        "Treeview.Heading",
        background=p["heading_bg"],
        foreground=p["secondary_fg"],
        font=FONTS["tree_heading"],
        padding=(8, 7),
        relief="flat",
        borderwidth=0,
    )
    style.map(
        "Treeview.Heading",
        background=[("active", p["heading_hover"])],
    )

    # Botones
    style.configure(
        "TButton",
        background=p["secondary"],
        foreground=p["secondary_fg"],
        bordercolor=p["border_strong"],
        lightcolor=p["secondary"],
        darkcolor=p["secondary"],
        borderwidth=1,
        relief="flat",
        padding=(12, 6),
        font=FONTS["body"],
        focuscolor=p["border_strong"],
    )
    style.map(
        "TButton",
        background=[("active", p["secondary_hover"]), ("disabled", p["tab_inactive"])],
        foreground=[("disabled", p["text_disabled"])],
    )

    style.configure(
        "Primary.TButton",
        background=p["primary"],
        foreground=p["primary_fg"],
        bordercolor=p["primary"],
        lightcolor=p["primary"],
        darkcolor=p["primary"],
        borderwidth=0,
        relief="flat",
        padding=(14, 7),
        font=FONTS["body_bold"],
        focuscolor=p["accent"],
    )
    style.map(
        "Primary.TButton",
        background=[("active", p["primary_hover"]), ("disabled", p["primary_disabled"])],
        foreground=[("disabled", p["primary_fg"])],
    )

    style.configure(
        "Secondary.TButton",
        background=p["secondary"],
        foreground=p["secondary_fg"],
        bordercolor=p["border_strong"],
        lightcolor=p["secondary"],
        darkcolor=p["secondary"],
        borderwidth=1,
        relief="flat",
        padding=(12, 6),
        font=FONTS["body"],
    )
    style.map(
        "Secondary.TButton",
        background=[("active", p["secondary_hover"]), ("disabled", p["tab_inactive"])],
        foreground=[("disabled", p["text_disabled"])],
    )

    style.configure(
        "Danger.TButton",
        background=p["danger_bg"],
        foreground=p["danger_fg"],
        bordercolor=p["danger_border"],
        lightcolor=p["danger_bg"],
        darkcolor=p["danger_bg"],
        borderwidth=1,
        relief="flat",
        padding=(12, 6),
        font=FONTS["body_bold"],
    )
    style.map(
        "Danger.TButton",
        background=[("active", p["danger_hover"]), ("disabled", p["tab_inactive"])],
        foreground=[("disabled", p["text_disabled"])],
    )

    style.configure(
        "Card.TButton",
        background=p["surface_alt"],
        foreground=p["text"],
        bordercolor=p["border_strong"],
        lightcolor=p["surface_alt"],
        darkcolor=p["surface_alt"],
        borderwidth=1,
        relief="flat",
        padding=(12, 8),
        font=FONTS["body"],
        anchor="w",
    )
    style.map(
        "Card.TButton",
        background=[("active", p["selection_bg"]), ("disabled", p["tab_inactive"])],
        foreground=[("disabled", p["text_disabled"])],
    )

    style.configure(
        "Header.TButton",
        background=p["header_btn"],
        foreground=p["header_fg"],
        bordercolor=p["header_btn_hover"],
        lightcolor=p["header_btn"],
        darkcolor=p["header_btn"],
        borderwidth=1,
        relief="flat",
        padding=(11, 5),
        font=FONTS["body"],
    )
    style.map(
        "Header.TButton",
        background=[("active", p["header_btn_hover"])],
    )

    # Entradas, Combos, Checkbuttons, Labelframes
    style.configure(
        "TEntry",
        fieldbackground=p["surface"],
        foreground=p["text"],
        bordercolor=p["border_strong"],
        lightcolor=p["border"],
        darkcolor=p["border"],
        padding=(6, 4),
    )
    style.configure(
        "TCombobox",
        fieldbackground=p["surface"],
        background=p["secondary"],
        foreground=p["text"],
        bordercolor=p["border_strong"],
        arrowcolor=p["secondary_fg"],
        padding=(6, 4),
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", p["surface"])],
        selectbackground=[("readonly", p["selection_bg"])],
        selectforeground=[("readonly", p["selection_fg"])],
    )
    style.configure("TCheckbutton", background=p["bg"], foreground=p["text"], font=FONTS["body"])
    style.configure("Card.TCheckbutton", background=p["surface"], foreground=p["text"], font=FONTS["body"])

    style.configure(
        "TLabelframe",
        background=p["surface"],
        bordercolor=p["border"],
        lightcolor=p["border"],
        darkcolor=p["border"],
        borderwidth=1,
    )
    style.configure(
        "TLabelframe.Label",
        background=p["surface"],
        foreground=p["secondary_fg"],
        font=FONTS["body_bold"],
    )

    style.configure(
        "Horizontal.TProgressbar",
        troughcolor=p["border"],
        background=p["primary"],
        bordercolor=p["border"],
        lightcolor=p["primary"],
        darkcolor=p["primary"],
        thickness=8,
    )
    return style


def make_card(
    parent: tk.Misc,
    padding: tuple[int, int] | int = 10,
    bg: str | None = None,
    border: str | None = None,
) -> tuple[tk.Frame, tk.Frame]:
    """Crea una tarjeta blanca con borde sutil de 1 px y devuelve (outer, inner)."""
    bg_color = bg or PALETTE["surface"]
    border_color = border or PALETTE["border"]
    outer = tk.Frame(
        parent,
        bg=bg_color,
        highlightbackground=border_color,
        highlightcolor=border_color,
        highlightthickness=1,
        bd=0,
    )
    if isinstance(padding, int):
        px, py = padding, padding
    else:
        px, py = padding
    inner = tk.Frame(outer, bg=bg_color, bd=0)
    inner.pack(fill="both", expand=True, padx=px, pady=py)
    return outer, inner


def make_kpi_card(
    parent: tk.Misc,
    title: str,
    value_var: tk.StringVar,
    bg: str | None = None,
    fg: str | None = None,
    border: str | None = None,
    large: bool = False,
) -> tk.Frame:
    """Tarjeta KPI compacta con etiqueta sutil y valor destacado."""
    bg_color = bg or PALETTE["surface"]
    fg_color = fg or PALETTE["text"]
    outer, inner = make_card(parent, padding=(12, 8), bg=bg_color, border=border)
    tk.Label(
        inner,
        text=title,
        bg=bg_color,
        fg=PALETTE["text_muted"] if bg_color == PALETTE["surface"] else fg_color,
        font=FONTS["kpi_label"],
        anchor="w",
    ).pack(fill="x")
    tk.Label(
        inner,
        textvariable=value_var,
        bg=bg_color,
        fg=fg_color,
        font=FONTS["kpi_value"] if large else FONTS["kpi_small"],
        anchor="w",
    ).pack(fill="x", pady=(2, 0))
    return outer


def attach_placeholder(
    entry: ttk.Entry,
    text_var: tk.StringVar,
    placeholder: str,
) -> tk.Label:
    """Agrega un placeholder visual sin modificar nunca ``text_var``."""
    lbl = tk.Label(
        entry,
        text=placeholder,
        bg=PALETTE["surface"],
        fg=PALETTE["text_disabled"],
        font=FONTS["small"],
        cursor="xterm",
        bd=0,
    )

    def sync(*_args):
        focused = entry.focus_get() == entry
        if text_var.get() or focused:
            lbl.place_forget()
        else:
            lbl.place(x=6, rely=0.5, anchor="w")

    lbl.bind("<Button-1>", lambda _e: entry.focus_set())
    entry.bind("<FocusIn>", sync, add="+")
    entry.bind("<FocusOut>", sync, add="+")
    text_var.trace_add("write", sync)
    sync()
    return lbl


def center_window(win: tk.Toplevel, parent: tk.Misc) -> None:
    """Centra un dialogo respecto a la ventana principal."""
    win.update_idletasks()
    pw = parent.winfo_width()
    ph = parent.winfo_height()
    px = parent.winfo_rootx()
    py = parent.winfo_rooty()
    ww = win.winfo_reqwidth()
    wh = win.winfo_reqheight()
    if win.winfo_width() > ww:
        ww = win.winfo_width()
    if win.winfo_height() > wh:
        wh = win.winfo_height()
    if pw > 1 and ph > 1:
        x = max(0, px + (pw - ww) // 2)
        y = max(0, py + (ph - wh) // 2)
        win.geometry(f"+{x}+{y}")
