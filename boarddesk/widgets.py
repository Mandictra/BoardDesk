"""Small custom widgets that give BoardDesk a modern, flat look on plain Tk."""
from __future__ import annotations

import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk

# ---------------------------------------------------------------- palette
P = dict(
    bg="#0e1014",        # page background
    side="#12151b",      # sidebar
    card="#171b22",      # cards / panels
    field="#0f1217",     # inputs, text areas
    border="#252a34",
    hover="#1f242e",
    sel="#24324d",
    text="#e7e9ee",
    muted="#8b93a3",
    faint="#5d6574",
    accent="#4c8dff",
    accent_hi="#6aa0ff",
    ok="#3ccf8e",
    warn="#f0b429",
    err="#ff5d5d",
)

ICONS = dict(monitor="", plot="", chip="", upload="", download="",
             tools="", refresh="", search="", folder="", save="",
             clear="", info="", warn="", check="", more="",
             history="", layers="", send="", power="", box="")


SCALE = 1.0


def px(n: float) -> int:
    """Pixel sizes are not DPI-scaled by Tk (fonts are) - scale them by hand."""
    return int(round(n * SCALE))


class Fonts:
    """Resolved once a Tk root exists."""
    ui = ("Segoe UI", 10)
    ui_small = ("Segoe UI", 9)
    ui_bold = ("Segoe UI Semibold", 10)
    title = ("Segoe UI Semibold", 16)
    stat = ("Segoe UI Semibold", 15)
    caps = ("Segoe UI Semibold", 8)
    brand = ("Segoe UI Semibold", 13)
    mono = ("Consolas", 10)
    mono_small = ("Consolas", 9)
    icon = ("Segoe MDL2 Assets", 12)
    icon_small = ("Segoe MDL2 Assets", 10)

    @classmethod
    def init(cls, root):
        global SCALE
        SCALE = max(1.0, root.winfo_fpixels("1i") / 96.0)
        fams = set(tkfont.families(root))
        ico = "Segoe Fluent Icons" if "Segoe Fluent Icons" in fams else "Segoe MDL2 Assets"
        cls.icon, cls.icon_small = (ico, 12), (ico, 10)
        if "Cascadia Mono" in fams:
            cls.mono, cls.mono_small = ("Cascadia Mono", 10), ("Cascadia Mono", 9)


# ---------------------------------------------------------------- page stack
class PageStack(ttk.Frame):
    """Notebook replacement without tabs (navigation lives in the sidebar).
    Keeps the select(index)/add(widget, text=...) API of ttk.Notebook."""

    def __init__(self, master, on_change=None, **kw):
        super().__init__(master, style="Page.TFrame", **kw)
        self.pages: list[ttk.Frame] = []
        self.current = None
        self.on_change = on_change

    def add(self, page, text=""):
        page.place(in_=self, x=0, y=0, relwidth=1, relheight=1)
        page.lower()
        self.pages.append(page)
        if self.current is None:
            self.select(0)

    def select(self, idx):
        if isinstance(idx, int):
            page = self.pages[idx]
        else:
            page = idx
        page.lift()
        self.current = self.pages.index(page)
        if self.on_change:
            self.on_change(self.current)

    def index(self, *_):
        return self.current


# ---------------------------------------------------------------- sidebar nav item
class NavItem(tk.Frame):
    def __init__(self, master, icon, text, command):
        super().__init__(master, bg=P["side"], cursor="hand2")
        self.command = command
        self.active = False
        self.bar = tk.Frame(self, width=3, bg=P["side"])
        self.bar.pack(side="left", fill="y")
        self.ic = tk.Label(self, text=icon, font=Fonts.icon, bg=P["side"], fg=P["muted"], width=2)
        self.ic.pack(side="left", padx=(14, 8), pady=9)
        self.lbl = tk.Label(self, text=text, font=Fonts.ui, bg=P["side"], fg=P["muted"], anchor="w")
        self.lbl.pack(side="left", fill="x", expand=True)
        for w in (self, self.ic, self.lbl):
            w.bind("<Button-1>", lambda e: self.command())
            w.bind("<Enter>", lambda e: self._paint(hover=True))
            w.bind("<Leave>", lambda e: self._paint())

    def set_active(self, on: bool):
        self.active = on
        self._paint()

    def _paint(self, hover=False):
        bg = P["hover"] if (self.active or hover) else P["side"]
        fg = P["text"] if (self.active or hover) else P["muted"]
        for w in (self, self.ic, self.lbl):
            w.configure(bg=bg)
        self.ic.configure(fg=P["accent"] if self.active else fg)
        self.lbl.configure(fg=fg, font=Fonts.ui_bold if self.active else Fonts.ui)
        self.bar.configure(bg=P["accent"] if self.active else bg)


# ---------------------------------------------------------------- segmented control
class Segmented(tk.Frame):
    def __init__(self, master, values, variable: tk.StringVar, command=None, bg=None, labels=None):
        super().__init__(master, bg=P["border"], padx=1, pady=1)
        self.var, self.command = variable, command
        self.items = {}
        for i, v in enumerate(values):
            lbl = tk.Label(self, text=(labels or {}).get(v, v), font=Fonts.ui_small, padx=6, pady=4,
                           cursor="hand2", bg=P["field"], fg=P["muted"])
            lbl.pack(side="left", fill="x", expand=True, padx=(0 if i == 0 else 1, 0))
            lbl.bind("<Button-1>", lambda e, v=v: self._pick(v))
            self.items[v] = lbl
        variable.trace_add("write", lambda *a: self._paint())
        self._paint()

    def _pick(self, v):
        self.var.set(v)
        if self.command:
            self.command()

    def _paint(self):
        for v, lbl in self.items.items():
            on = self.var.get() == v
            lbl.configure(bg=P["accent"] if on else P["field"], fg="white" if on else P["muted"],
                          font=Fonts.ui_bold if on else Fonts.ui_small)


# ---------------------------------------------------------------- toggle switch
class Switch(tk.Frame):
    W, H = 34, 18

    def __init__(self, master, text, variable: tk.BooleanVar, command=None, bg=None, hint=None):
        bg = bg or P["card"]
        super().__init__(master, bg=bg, cursor="hand2")
        self.var, self.command = variable, command
        self.W, self.H = px(34), px(18)
        self.cv = tk.Canvas(self, width=self.W, height=self.H, bg=bg, highlightthickness=0)
        self.cv.pack(side="left")
        col = tk.Frame(self, bg=bg)
        col.pack(side="left", padx=(8, 0))
        self.lbl = tk.Label(col, text=text, font=Fonts.ui, bg=bg, fg=P["text"])
        self.lbl.pack(anchor="w")
        widgets = [self, self.cv, self.lbl, col]
        if hint:
            h = tk.Label(col, text=hint, font=Fonts.ui_small, bg=bg, fg=P["faint"])
            h.pack(anchor="w")
            widgets.append(h)
        for w in widgets:
            w.bind("<Button-1>", self._toggle)
        variable.trace_add("write", lambda *a: self._paint())
        self._paint()

    def _toggle(self, _e=None):
        self.var.set(not self.var.get())
        if self.command:
            self.command()

    def _paint(self):
        c, w, h = self.cv, self.W, self.H
        c.delete("all")
        on = bool(self.var.get())
        fill = P["accent"] if on else "#2c323d"
        r = h / 2
        c.create_oval(0, 0, h, h, fill=fill, outline=fill)
        c.create_oval(w - h, 0, w, h, fill=fill, outline=fill)
        c.create_rectangle(r, 0, w - r, h, fill=fill, outline=fill)
        x = w - r if on else r
        k = px(3)
        c.create_oval(x - r + k, k, x + r - k, h - k, fill="white", outline="white")


# ---------------------------------------------------------------- chip toggle (compact, for toolbars)
class Chip(tk.Label):
    def __init__(self, master, text, variable: tk.BooleanVar, command=None, bg=None):
        super().__init__(master, text=text, font=Fonts.ui_small, padx=10, pady=3, cursor="hand2")
        self.var, self.command, self.bg = variable, command, bg or P["card"]
        self.bind("<Button-1>", self._toggle)
        variable.trace_add("write", lambda *a: self._paint())
        self._paint()

    def _toggle(self, _e=None):
        self.var.set(not self.var.get())
        if self.command:
            self.command()

    def _paint(self):
        on = bool(self.var.get())
        self.configure(bg=P["sel"] if on else P["field"], fg=P["text"] if on else P["muted"],
                       highlightthickness=1, highlightbackground=P["accent"] if on else P["border"])


# ---------------------------------------------------------------- icon button
class IconButton(tk.Label):
    def __init__(self, master, icon, command, tip=None, bg=None, size="normal"):
        self.bg = bg or P["card"]
        super().__init__(master, text=icon, font=Fonts.icon if size == "normal" else Fonts.icon_small,
                         bg=self.bg, fg=P["muted"], padx=7, pady=4, cursor="hand2")
        self.bind("<Button-1>", lambda e: command())
        self.bind("<Enter>", lambda e: self.configure(bg=P["hover"], fg=P["text"]))
        self.bind("<Leave>", lambda e: self.configure(bg=self.bg, fg=P["muted"]))
        if tip:
            Tooltip(self, tip)


class Tooltip:
    def __init__(self, widget, text):
        self.w, self.text, self.tip = widget, text, None
        widget.bind("<Enter>", self.show, add="+")
        widget.bind("<Leave>", self.hide, add="+")

    def show(self, _e=None):
        if self.tip:
            return
        x = self.w.winfo_rootx() + self.w.winfo_width() // 2
        y = self.w.winfo_rooty() + self.w.winfo_height() + 6
        self.tip = tk.Toplevel(self.w)
        self.tip.wm_overrideredirect(True)
        self.tip.attributes("-topmost", True)
        tk.Label(self.tip, text=self.text, font=Fonts.ui_small, bg="#2a303b", fg=P["text"],
                 padx=8, pady=4).pack()
        self.tip.update_idletasks()
        self.tip.geometry(f"+{x - self.tip.winfo_width() // 2}+{y}")

    def hide(self, _e=None):
        if self.tip:
            self.tip.destroy()
            self.tip = None


# ---------------------------------------------------------------- entry with placeholder
class SearchEntry(tk.Frame):
    def __init__(self, master, variable, placeholder="Search", width=22, on_enter=None, icon=True, bg=None):
        super().__init__(master, bg=P["field"], highlightthickness=1, highlightbackground=P["border"],
                         highlightcolor=P["accent"])
        if icon:
            tk.Label(self, text=ICONS["search"], font=Fonts.icon_small, bg=P["field"],
                     fg=P["faint"]).pack(side="left", padx=(8, 0))
        self.var, self.placeholder = variable, placeholder
        self.e = tk.Entry(self, textvariable=variable, width=width, relief="flat", bg=P["field"],
                          fg=P["text"], insertbackground=P["text"], font=Fonts.ui,
                          disabledbackground=P["field"])
        self.e.pack(side="left", fill="x", expand=True, padx=8, pady=5)
        self._ph = False
        self.e.bind("<FocusIn>", self._in)
        self.e.bind("<FocusOut>", self._out)
        if on_enter:
            self.e.bind("<Return>", lambda e: on_enter())
        self._out()

    def _in(self, _e=None):
        if self._ph:
            self._ph = False
            self.e.configure(fg=P["text"])
            self.var.set("")

    def _out(self, _e=None):
        if not self.var.get():
            self._ph = True
            self.e.configure(fg=P["faint"])
            self.var.set(self.placeholder)

    def value(self):
        return "" if self._ph else self.var.get()

    def clear(self):
        self.var.set("")
        if self.focus_get() is not self.e:
            self._out()


# ---------------------------------------------------------------- stat card
class StatCard(tk.Frame):
    def __init__(self, master, icon, title):
        super().__init__(master, bg=P["card"], highlightthickness=1, highlightbackground=P["border"])
        top = tk.Frame(self, bg=P["card"])
        top.pack(fill="x", padx=16, pady=(14, 0))
        tk.Label(top, text=icon, font=Fonts.icon_small, bg=P["card"], fg=P["accent"]).pack(side="left")
        self.title = tk.Label(top, text=title.upper(), font=Fonts.caps, bg=P["card"], fg=P["muted"])
        self.title.pack(side="left", padx=6)
        self.value = tk.Label(self, text="—", font=Fonts.stat, bg=P["card"], fg=P["text"], anchor="w")
        self.value.pack(fill="x", padx=16, pady=(6, 0))
        self.sub = tk.Label(self, text="", font=Fonts.ui_small, bg=P["card"], fg=P["muted"], anchor="w",
                            justify="left")
        self.sub.pack(fill="x", padx=16, pady=(0, 4))
        self.bar = tk.Canvas(self, height=px(5), bg=P["card"], highlightthickness=0)
        self.bar.pack(fill="x", padx=16, pady=(4, 14))
        self.bind("<Configure>", lambda e: self.after_idle(self._draw))
        self.frac = None

    def retitle(self, title):
        self.title.configure(text=title.upper())

    def set(self, value="—", sub="", frac=None):
        self.value.configure(text=value)
        self.sub.configure(text=sub)
        self.frac = frac
        self._draw()

    def _draw(self):
        c = self.bar
        c.delete("all")
        w = c.winfo_width()
        if self.frac is None or w < 10:
            return
        h = px(5)
        c.create_rectangle(0, 0, w, h, fill=P["field"], outline="")
        col = P["err"] if self.frac > 0.9 else P["warn"] if self.frac > 0.75 else P["accent"]
        c.create_rectangle(0, 0, max(3, int(w * min(1, self.frac))), h, fill=col, outline="")


# ---------------------------------------------------------------- action tile
class ActionTile(tk.Frame):
    def __init__(self, master, icon, title, desc, command, primary=False):
        super().__init__(master, bg=P["card"], highlightthickness=1,
                         highlightbackground=P["accent"] if primary else P["border"], cursor="hand2")
        self.command = command
        self.primary = primary
        self.ic = tk.Label(self, text=icon, font=(Fonts.icon[0], 18), bg=P["card"],
                           fg=P["accent"] if primary else P["muted"])
        self.ic.pack(anchor="w", padx=18, pady=(16, 8))
        self.t = tk.Label(self, text=title, font=Fonts.ui_bold, bg=P["card"], fg=P["text"], anchor="w")
        self.t.pack(fill="x", padx=18)
        self.d = tk.Label(self, text=desc, font=Fonts.ui_small, bg=P["card"], fg=P["muted"], anchor="w",
                          justify="left", wraplength=260)
        self.d.pack(fill="x", padx=18, pady=(2, 16))
        for w in (self, self.ic, self.t, self.d):
            w.bind("<Button-1>", lambda e: self.command())
            w.bind("<Enter>", lambda e: self._paint(True))
            w.bind("<Leave>", lambda e: self._paint(False))
        self.bind("<Configure>", lambda e: self.d.configure(wraplength=max(120, e.width - 40)))

    def _paint(self, hover):
        bg = P["hover"] if hover else P["card"]
        for w in (self, self.ic, self.t, self.d):
            w.configure(bg=bg)
        if not self.primary:
            self.configure(highlightbackground=P["faint"] if hover else P["border"])
