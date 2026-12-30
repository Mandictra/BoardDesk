"""BoardDesk - serial monitor + flasher + board inspector for ESP32 / STM32 / Arduino."""
from __future__ import annotations

import codecs
import contextlib
import glob
import json
import logging
import os
import queue
import re
import tempfile
import threading
import time
import traceback
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import serial

from . import __version__
from . import avr_board as avr
from . import esp_board as espb
from . import espparse as ep
from . import paths
from . import ports as portscan
from . import stm32_board as stm
from .widgets import (ICONS, P, ActionTile, Chip, Fonts, IconButton, NavItem, PageStack, SearchEntry,
                      Segmented, StatCard, Switch, Tooltip, px)

FAMILIES = ("ESP32", "STM32", "Arduino AVR")
BAUDS = ("300", "1200", "2400", "4800", "9600", "19200", "38400", "57600", "74880", "115200",
         "230400", "250000", "460800", "500000", "921600", "1000000", "2000000")
FLASH_BAUDS = ("115200", "230400", "460800", "921600", "1500000", "2000000")
LINE_ENDINGS = {"LF": b"\n", "CR+LF": b"\r\n", "CR": b"\r", "None": b""}
STM_BACKENDS = ("ST-Link (SWD, pyOCD)", "UART bootloader (BOOT0=1)", "USB DFU (dfu-util)",
                "CubeProgrammer - SWD", "CubeProgrammer - UART", "CubeProgrammer - USB DFU")
STM_FAMILIES = ("auto", "F0", "F1", "F2", "F3", "F4", "F7", "G0", "G4", "H7", "L0", "L1", "L4", "WB")
CONFIG_PATH = paths.config_path()
CONFIG_DIR = os.path.dirname(CONFIG_PATH)
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
PERCENT = re.compile(r"(\d{1,3}(?:\.\d+)?)\s?%")
BOOT_OFFSET_BY_CHIP = {"ESP32": 0x1000, "ESP32-S2": 0x1000, "ESP32-P4": 0x2000, "ESP32-C5": 0x2000}

C = dict(bg=P["bg"], panel=P["card"], field=P["field"], fg=P["text"], dim=P["muted"],
         accent=P["accent"], ok=P["ok"], warn=P["warn"], err=P["err"], sel=P["sel"])


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
class ConsoleWriter:
    """File-like object: worker-thread stdout -> GUI console (handles \\r progress)."""

    def __init__(self, app):
        self.app = app
        self.buf = ""

    def write(self, s):
        if not s:
            return 0
        s = ANSI.sub("", s)
        self.buf += s
        while True:
            idx = min([i for i in (self.buf.find("\n"), self.buf.find("\r")) if i >= 0], default=-1)
            if idx < 0:
                break
            line, sep, self.buf = self.buf[:idx], self.buf[idx], self.buf[idx + 1:]
            if line.strip():
                self.app.log(line, replace=(sep == "\r"))
            m = PERCENT.search(line)
            if m:
                self.app.progress(float(m.group(1)), 100)
        return len(s)

    def flush(self):
        if self.buf.strip():
            self.app.log(self.buf)
        self.buf = ""

    def isatty(self):
        return False


class GuiLogHandler(logging.Handler):
    def __init__(self, app):
        super().__init__(logging.INFO)
        self.app = app

    def emit(self, record):
        try:
            self.app.log(ANSI.sub("", self.format(record)))
        except Exception:
            pass


def _existing(path):
    """A saved tool path, or None if it no longer exists (e.g. a flash drive got a new letter)."""
    return path if path and os.path.isfile(path) else None


def usage_text(used, total):
    if used is None:
        return "—"
    if not total:
        return ep.human(used)
    return f"{ep.human(used)}  ·  {100 * used / total:.0f}%"


def latest_arduino_build(platform_prefixes: tuple[str, ...]):
    root = os.path.join(os.environ.get("LOCALAPPDATA", ""), "arduino", "sketches")
    best = None
    for opt in glob.glob(os.path.join(root, "*", "build.options.json")):
        try:
            with open(opt, encoding="utf-8") as f:
                fqbn = json.load(f).get("fqbn", "")
        except Exception:
            continue
        if not fqbn.lower().startswith(tuple(p.lower() for p in platform_prefixes)):
            continue
        folder = os.path.dirname(opt)
        outs = glob.glob(os.path.join(folder, "*.ino.bin")) + glob.glob(os.path.join(folder, "*.ino.hex"))
        if not outs:
            continue
        mtime = max(os.path.getmtime(o) for o in outs)
        if best is None or mtime > best[0]:
            best = (mtime, folder, fqbn)
    return best


# --------------------------------------------------------------------------
# Plotter
# --------------------------------------------------------------------------
class Plotter(tk.Frame):
    COLORS = ("#4c8dff", "#ff8a65", "#3ccf8e", "#c39bff", "#f0b429", "#4dd0e1", "#ff6b81", "#9ccc65")
    NUM = r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?"

    def __init__(self, master):
        super().__init__(master, bg=P["field"])
        self.paused = tk.BooleanVar(value=False)
        self.points = tk.IntVar(value=300)
        self.canvas = tk.Canvas(self, bg=P["field"], highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, padx=8, pady=8)
        self.canvas.bind("<Configure>", lambda e: setattr(self, "dirty", True))
        self.series: dict[str, list[float]] = {}
        self.dirty = True
        self.after(60, self._tick)

    def clear(self):
        self.series.clear()
        self.dirty = True

    def add_line(self, line: str):
        if self.paused.get():
            return
        line = line.strip()
        if not line or not re.fullmatch(r"[\w\s:=.,;|+\-\t]*", line):
            return
        pairs = re.findall(r"([A-Za-z_][\w ]*?)\s*[:=]\s*(" + self.NUM + ")", line)
        if pairs:
            values = [(k.strip(), float(v)) for k, v in pairs]
        else:
            nums = re.findall(self.NUM, line)
            if not nums:
                return
            values = [(f"value {i + 1}", float(v)) for i, v in enumerate(nums)]
        keep = self._keep()
        for k, v in values:
            s = self.series.setdefault(k, [])
            s.append(v)
            if len(s) > keep:
                del s[:len(s) - keep]
        self.dirty = True

    def _keep(self):
        try:
            return max(10, int(self.points.get()))
        except (tk.TclError, ValueError):
            return 300

    def _tick(self):
        if self.dirty and self.winfo_ismapped():
            self.dirty = False
            self._draw()
        self.after(60, self._tick)

    def _draw(self):
        cv = self.canvas
        cv.delete("all")
        w, h = cv.winfo_width(), cv.winfo_height()
        if not self.series or w < 50:
            cv.create_text(w // 2, h // 2 - 14, text=ICONS["plot"], fill=P["faint"], font=(Fonts.icon[0], 26))
            cv.create_text(w // 2, h // 2 + 22, text="Waiting for numbers from the board", fill=P["muted"],
                           font=Fonts.ui)
            return
        allv = [v for s in self.series.values() for v in s]
        lo, hi = min(allv), max(allv)
        if hi == lo:
            hi, lo = hi + 1, lo - 1
        pad = (hi - lo) * 0.08
        lo, hi = lo - pad, hi + pad
        left, top, right, bottom = 64, 30, w - 12, h - 16
        for i in range(6):
            y = top + (bottom - top) * i / 5
            val = hi - (hi - lo) * i / 5
            cv.create_line(left, y, right, y, fill="#1b2029")
            cv.create_text(left - 8, y, text=f"{val:.4g}", anchor="e", fill=P["faint"], font=Fonts.mono_small)
        keep = self._keep()
        for idx, (name, s) in enumerate(self.series.items()):
            col = self.COLORS[idx % len(self.COLORS)]
            if len(s) > 1:
                step = (right - left) / (keep - 1)
                start = right - step * (len(s) - 1)
                pts = []
                for j, v in enumerate(s):
                    pts += [start + j * step, bottom - (v - lo) / (hi - lo) * (bottom - top)]
                cv.create_line(*pts, fill=col, width=2, smooth=False)
            x0 = left + idx * 150
            cv.create_rectangle(x0, 4, x0 + 10, 14, fill=col, outline="")
            cv.create_text(x0 + 16, 9, anchor="w", fill=P["text"], text=f"{name}  {s[-1]:.4g}", font=Fonts.ui_small)


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("BoardDesk")
        self._set_icon()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"{min(1700, int(sw * 0.88))}x{min(1050, int(sh * 0.82))}+20+10")
        self.minsize(1000, 640)
        self.configure(bg=P["bg"])
        self.cfg = self._load_cfg()
        self.uiq: queue.Queue = queue.Queue()
        self.rxq: queue.Queue = queue.Queue()
        self.busy = False
        self.ser: serial.Serial | None = None
        self.ser_port = None
        self.want_connected = False
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.rx_partial = ""
        self.rx_partial_t = 0.0
        self.history: list[str] = []
        self.hist_i = 0
        self.port_infos: list[portscan.PortInfo] = []
        self.last_esp: dict | None = None
        self.last_stm: dict | None = None
        self.esp_rows: list[tuple[int, str]] = []

        self.report_callback_exception = self._ui_error
        self._style()
        self._build()
        logging.getLogger().addHandler(GuiLogHandler(self))
        logging.getLogger().setLevel(logging.INFO)
        logging.getLogger("pyocd").setLevel(logging.WARNING)
        self.refresh_ports()
        self.after(30, self._pump)
        self.after(1500, self._auto_refresh_ports)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------- config ----------------
    def _set_icon(self):
        ico = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "boarddesk.ico")
        with contextlib.suppress(Exception):
            self.iconbitmap(default=ico)

    def _load_cfg(self):
        # First portable run: start from the existing %APPDATA% settings, if any.
        src = CONFIG_PATH if os.path.exists(CONFIG_PATH) else paths.APPDATA_CONFIG
        try:
            with open(src, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_cfg(self):
        self.cfg.update(
            port=self.port_var.get().split()[0] if self.port_var.get() else "",
            baud=self.baud_var.get(), family=self.family.get(), flash_baud=self.flash_baud.get(),
            line_ending=self.eol_var.get(), stm_backend=self.stm_backend.get(),
            stm_target=self.stm_target.get(), avr_board=self.avr_board.get(),
            avrdude=self.tool_avrdude.get(), cube=self.tool_cube.get(), dfu=self.tool_dfu.get(),
            timestamps=self.ts_var.get(),
        )
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, indent=2)

    def _ui_error(self, exc, val, tb):
        """Button handlers run without a console under pythonw - show errors instead of losing them."""
        self._log("".join(traceback.format_exception(exc, val, tb)).rstrip(), False)
        messagebox.showerror("Something went wrong", f"{exc.__name__}: {val}")

    def _on_close(self):
        try:
            self._save_cfg()
        except Exception:
            pass
        self.want_connected = False
        self.close_serial()
        self.destroy()

    # ---------------- look ----------------
    def _style(self):
        Fonts.init(self)
        s = ttk.Style(self)
        s.theme_use("clam")
        card, field, border = P["card"], P["field"], P["border"]
        s.configure(".", background=card, foreground=P["text"], fieldbackground=field,
                    bordercolor=border, lightcolor=card, darkcolor=card, font=Fonts.ui,
                    troughcolor=field, selectbackground=P["sel"], selectforeground=P["text"],
                    insertcolor=P["text"], focuscolor=card, arrowcolor=P["muted"])
        s.configure("TFrame", background=card)
        s.configure("Page.TFrame", background=P["bg"])
        s.configure("TLabel", background=card, foreground=P["text"])
        s.configure("Muted.TLabel", foreground=P["muted"], font=Fonts.ui_small)
        s.configure("Faint.TLabel", foreground=P["faint"], font=Fonts.ui_small)
        s.configure("Field.TLabel", foreground=P["muted"], font=Fonts.ui_small)
        s.configure("CardTitle.TLabel", font=Fonts.ui_bold)
        s.configure("Title.TLabel", background=P["bg"], font=Fonts.title)
        s.configure("PageMuted.TLabel", background=P["bg"], foreground=P["muted"], font=Fonts.ui_small)
        s.configure("Caps.TLabel", foreground=P["muted"], font=Fonts.caps)

        def button(name, bg, fg, hover, bd=None):
            s.configure(name, background=bg, foreground=fg, bordercolor=bd or bg, lightcolor=bg,
                        darkcolor=bg, padding=(14, 6), font=Fonts.ui, focusthickness=0, relief="flat")
            s.map(name, background=[("disabled", card), ("pressed", hover), ("active", hover)],
                  lightcolor=[("active", hover)], darkcolor=[("active", hover)],
                  foreground=[("disabled", P["faint"])])
        button("TButton", "#202632", P["text"], "#2a3140", border)
        button("Accent.TButton", P["accent"], "white", P["accent_hi"])
        button("Danger.TButton", "#2a1518", P["err"], "#3a1b1f", "#4a2227")
        button("Ghost.TButton", card, P["muted"], P["hover"])
        s.configure("Accent.TButton", font=Fonts.ui_bold)

        for w in ("TEntry", "TCombobox", "TSpinbox"):
            s.configure(w, fieldbackground=field, background=field, bordercolor=border, lightcolor=field,
                        darkcolor=field, padding=(8, 5), arrowsize=13, foreground=P["text"])
            s.map(w, bordercolor=[("focus", P["accent"])], lightcolor=[("focus", field)],
                  fieldbackground=[("readonly", field), ("disabled", card)],
                  foreground=[("readonly", P["text"]), ("disabled", P["faint"])],
                  background=[("readonly", field), ("active", field)])
        self.option_add("*TCombobox*Listbox.background", field)
        self.option_add("*TCombobox*Listbox.foreground", P["text"])
        self.option_add("*TCombobox*Listbox.selectBackground", P["sel"])
        self.option_add("*TCombobox*Listbox.selectForeground", P["text"])
        self.option_add("*TCombobox*Listbox.font", Fonts.ui)
        self.option_add("*TCombobox*Listbox.borderWidth", 0)

        s.configure("Treeview", background=card, fieldbackground=card, foreground=P["text"], rowheight=px(25),
                    font=Fonts.ui, bordercolor=card, lightcolor=card, darkcolor=card, borderwidth=0)
        s.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        s.map("Treeview", background=[("selected", P["sel"])], foreground=[("selected", P["text"])])
        s.configure("Treeview.Heading", background=card, foreground=P["muted"], font=Fonts.caps,
                    bordercolor=card, lightcolor=card, darkcolor=card, relief="flat", padding=(6, 6))
        s.map("Treeview.Heading", background=[("active", card)])

        for orient in ("Vertical", "Horizontal"):
            s.layout(f"Slim.{orient}.TScrollbar", [(f"{orient}.Scrollbar.trough", {"children": [
                (f"{orient}.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})], "sticky": "nswe"})])
            s.configure(f"Slim.{orient}.TScrollbar", troughcolor=field, background="#2a303b",
                        bordercolor=field, lightcolor="#2a303b", darkcolor="#2a303b", arrowsize=8, width=8)
            s.map(f"Slim.{orient}.TScrollbar", background=[("active", "#3a4250")])
        s.configure("Slim.Horizontal.TProgressbar", troughcolor=field, background=P["accent"],
                    bordercolor=field, lightcolor=P["accent"], darkcolor=P["accent"], thickness=6)
        s.configure("TSeparator", background=border)
        s.configure("TPanedwindow", background=P["bg"])
        s.configure("Sash", sashthickness=6, gripcount=0, background=P["bg"])

    def _text(self, master, height=10, font=None, bg=None):
        frame = tk.Frame(master, bg=bg or P["field"])
        t = tk.Text(frame, height=height, bg=bg or P["field"], fg=P["text"], insertbackground=P["text"],
                    relief="flat", bd=0, wrap="char", font=font or Fonts.mono, selectbackground=P["sel"],
                    undo=False, padx=14, pady=10, highlightthickness=0, spacing1=1, spacing3=1)
        sb = ttk.Scrollbar(frame, command=t.yview, style="Slim.Vertical.TScrollbar")
        t.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        t.pack(side="left", fill="both", expand=True)
        for tag, col in (("err", P["err"]), ("warn", P["warn"]), ("info", P["ok"]), ("dbg", P["faint"]),
                         ("boot", "#8ab4ff"), ("tx", "#c39bff"), ("sys", P["faint"]), ("ts", "#4f5766")):
            t.tag_configure(tag, foreground=col)
        return frame, t

    def _page(self, title, subtitle=""):
        page = ttk.Frame(self.nb, style="Page.TFrame", padding=(28, 20, 28, 18))
        head = ttk.Frame(page, style="Page.TFrame")
        head.pack(fill="x", pady=(0, 16))
        left = ttk.Frame(head, style="Page.TFrame")
        left.pack(side="left", fill="x", expand=True)
        ttk.Label(left, text=title, style="Title.TLabel").pack(anchor="w")
        sub = ttk.Label(left, text=subtitle, style="PageMuted.TLabel")
        sub.pack(anchor="w", pady=(2, 0))
        actions = ttk.Frame(head, style="Page.TFrame")
        actions.pack(side="right", anchor="s")
        self.nb.add(page, text=title)
        return page, actions, sub

    def _card(self, parent, title=None, subtitle=None, pad=(18, 14, 18, 18)):
        card = tk.Frame(parent, bg=P["card"], highlightthickness=1, highlightbackground=P["border"])
        right = None
        sub = None
        if title:
            hdr = ttk.Frame(card)
            hdr.pack(fill="x", padx=18, pady=(14, 0))
            tl = ttk.Frame(hdr)
            tl.pack(side="left", fill="x", expand=True)
            ttk.Label(tl, text=title, style="CardTitle.TLabel").pack(anchor="w")
            sub = ttk.Label(tl, text=subtitle or "", style="Muted.TLabel")
            if subtitle is not None:
                sub.pack(anchor="w")
            right = ttk.Frame(hdr)
            right.pack(side="right")
        body = ttk.Frame(card, padding=pad)
        body.pack(fill="both", expand=True)
        card.right, card.body, card.sub = right, body, sub
        return card

    @staticmethod
    def _field(parent, label, widget_factory, row, col=0, colspan=1, sticky="we", padx=(0, 14)):
        ttk.Label(parent, text=label, style="Field.TLabel").grid(row=row, column=col, columnspan=colspan,
                                                                sticky="w", padx=padx)
        w = widget_factory(parent)
        w.grid(row=row + 1, column=col, columnspan=colspan, sticky=sticky, padx=padx, pady=(3, 10))
        return w

    # ---------------- layout ----------------
    def _build(self):
        # ---- sidebar
        side = tk.Frame(self, bg=P["side"], width=px(196))
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        tk.Frame(self, bg=P["border"], width=1).pack(side="left", fill="y")
        brand = tk.Frame(side, bg=P["side"])
        brand.pack(fill="x", padx=18, pady=(20, 22))
        tk.Label(brand, text=ICONS["chip"], font=(Fonts.icon[0], 18), bg=P["side"], fg=P["accent"]).pack(side="left")
        bt = tk.Frame(brand, bg=P["side"])
        bt.pack(side="left", padx=10)
        tk.Label(bt, text="BoardDesk", font=Fonts.brand, bg=P["side"], fg=P["text"]).pack(anchor="w")
        tk.Label(bt, text=f"version {__version__}", font=Fonts.ui_small, bg=P["side"],
                 fg=P["faint"]).pack(anchor="w")

        tk.Label(side, text="BOARD TYPE", font=Fonts.caps, bg=P["side"], fg=P["faint"]).pack(anchor="w", padx=20)
        self.family = tk.StringVar(value=self.cfg.get("family", "ESP32"))
        Segmented(side, FAMILIES, self.family, self._family_changed,
                  labels={"Arduino AVR": "AVR"}).pack(fill="x", padx=18, pady=(6, 22))

        tk.Label(side, text="WORKSPACE", font=Fonts.caps, bg=P["side"], fg=P["faint"]).pack(anchor="w", padx=20,
                                                                                           pady=(0, 4))
        self.nav = []
        for i, (icon, text) in enumerate(((ICONS["monitor"], "Serial monitor"), (ICONS["plot"], "Plotter"),
                                          (ICONS["chip"], "Device"), (ICONS["upload"], "Flash & upload"),
                                          (ICONS["download"], "Backup & extract"), (ICONS["tools"], "Tools"))):
            item = NavItem(side, icon, text, lambda i=i: self.nb.select(i))
            item.pack(fill="x")
            self.nav.append(item)

        conn = tk.Frame(side, bg=P["card"], highlightthickness=1, highlightbackground=P["border"])
        conn.pack(side="bottom", fill="x", padx=14, pady=16)
        row = tk.Frame(conn, bg=P["card"])
        row.pack(fill="x", padx=12, pady=(10, 0))
        self.conn_dot = tk.Label(row, text="●", font=Fonts.ui_small, bg=P["card"], fg=P["faint"])
        self.conn_dot.pack(side="left")
        self.conn_text = tk.Label(row, text="Not connected", font=Fonts.ui_bold, bg=P["card"], fg=P["text"])
        self.conn_text.pack(side="left", padx=6)
        self.conn_sub = tk.Label(conn, text="Pick a port and press Connect", font=Fonts.ui_small, bg=P["card"],
                                 fg=P["muted"], anchor="w", justify="left", wraplength=px(160))
        self.conn_sub.pack(fill="x", padx=12, pady=(2, 10))

        # ---- main column
        main = ttk.Frame(self, style="Page.TFrame")
        main.pack(side="left", fill="both", expand=True)

        header = tk.Frame(main, bg=P["bg"])
        header.pack(side="top", fill="x", padx=28, pady=(16, 0))
        self.port_var = tk.StringVar()
        pw = tk.Frame(header, bg=P["bg"])
        pw.pack(side="left", fill="x", expand=True)
        tk.Label(pw, text="PORT", font=Fonts.caps, bg=P["bg"], fg=P["faint"]).pack(anchor="w")
        prow = tk.Frame(pw, bg=P["bg"])
        prow.pack(fill="x", pady=(3, 0))
        self.port_combo = ttk.Combobox(prow, textvariable=self.port_var, state="readonly")
        self.port_combo.pack(side="left", fill="x", expand=True)
        self.port_combo.bind("<<ComboboxSelected>>", self._port_selected)
        IconButton(prow, ICONS["refresh"], self.refresh_ports, "Rescan ports", bg=P["bg"]).pack(side="left", padx=4)
        bw = tk.Frame(header, bg=P["bg"])
        bw.pack(side="left", padx=(10, 0))
        tk.Label(bw, text="BAUD", font=Fonts.caps, bg=P["bg"], fg=P["faint"]).pack(anchor="w")
        self.baud_var = tk.StringVar(value=self.cfg.get("baud", "115200"))
        bc = ttk.Combobox(bw, textvariable=self.baud_var, values=BAUDS, width=10)
        bc.pack(pady=(3, 0))
        bc.bind("<<ComboboxSelected>>", lambda e: self._apply_baud())
        bc.bind("<Return>", lambda e: self._apply_baud())
        btns = tk.Frame(header, bg=P["bg"])
        btns.pack(side="left", padx=(12, 0), anchor="s")
        ttk.Button(btns, text="Reset board", command=self.reset_board).pack(side="left", padx=(0, 8))
        self.conn_btn = ttk.Button(btns, text="Connect", style="Accent.TButton", width=11,
                                   command=self.toggle_connect)
        self.conn_btn.pack(side="left")

        # footer (status bar) + output drawer, packed bottom-up
        footer = tk.Frame(main, bg=P["side"], highlightthickness=0)
        footer.pack(side="bottom", fill="x")
        tk.Frame(main, bg=P["border"], height=1).pack(side="bottom", fill="x")
        self.status_var = tk.StringVar(value="Ready")
        tk.Label(footer, textvariable=self.status_var, font=Fonts.ui_small, bg=P["side"], fg=P["muted"],
                 anchor="w").pack(side="left", padx=16, pady=6)
        self.out_toggle = tk.Label(footer, text="Output  ▴", font=Fonts.ui_small, bg=P["side"], fg=P["muted"],
                                   cursor="hand2", padx=12)
        self.out_toggle.pack(side="right", padx=(0, 8))
        self.out_toggle.bind("<Button-1>", lambda e: self.toggle_output())
        self.pbar = ttk.Progressbar(footer, length=200, maximum=100, style="Slim.Horizontal.TProgressbar")
        self.pbar.pack(side="right", padx=8)

        self.drawer = tk.Frame(main, bg=P["card"], height=px(190), highlightthickness=1,
                               highlightbackground=P["border"])
        self.drawer.pack_propagate(False)
        dh = ttk.Frame(self.drawer)
        dh.pack(fill="x", padx=(16, 6), pady=(6, 2))
        ttk.Label(dh, text="TOOL OUTPUT", style="Caps.TLabel").pack(side="left")
        IconButton(dh, "\ue8bb", lambda: self.toggle_output(False), "Hide", size="small").pack(side="right")
        IconButton(dh, "\ue74d", lambda: self.console.delete("1.0", "end"), "Clear output",
                   size="small").pack(side="right")
        cf, self.console = self._text(self.drawer, height=6, font=Fonts.mono_small, bg=P["card"])
        cf.pack(fill="both", expand=True, padx=2, pady=(0, 2))
        self.output_open = False

        self.nb = PageStack(main, on_change=self._page_changed)
        self.nb.pack(side="top", fill="both", expand=True)

        self._build_monitor()
        self._build_plotter()
        self._build_info()
        self._build_flash()
        self._build_backup()
        self._build_tools()
        self.nb.select(0)
        self._family_changed()
        self._conn_ui("off")

    def _page_changed(self, idx):
        for i, item in enumerate(getattr(self, "nav", [])):
            item.set_active(i == idx)

    def toggle_output(self, show=None):
        show = (not self.output_open) if show is None else show
        if show and not self.output_open:
            self.drawer.pack(side="bottom", fill="x", padx=28, pady=(0, 14), before=self.nb)
            self.console.see("end")
        elif not show and self.output_open:
            self.drawer.pack_forget()
        self.output_open = show
        self.out_toggle.configure(text="Output  ▾" if show else "Output  ▴", fg=P["muted"])

    def _conn_ui(self, state):
        port = self.ser_port or self.current_port() or ""
        if state == "on":
            self.conn_btn.configure(text="Disconnect", style="Danger.TButton")
            self.conn_dot.configure(fg=P["ok"])
            self.conn_text.configure(text="Connected")
            self.conn_sub.configure(text=f"{port}  ·  {self.baud_var.get()} baud")
        elif state == "wait":
            self.conn_btn.configure(text="Disconnect", style="Danger.TButton")
            self.conn_dot.configure(fg=P["warn"])
            self.conn_text.configure(text="Waiting…")
            self.conn_sub.configure(text=f"{port} went away - reconnecting when it returns")
        else:
            self.conn_btn.configure(text="Connect", style="Accent.TButton")
            self.conn_dot.configure(fg=P["faint"])
            self.conn_text.configure(text="Not connected")
            self.conn_sub.configure(text=f"{port} ready" if port else "Pick a port and press Connect")
        if hasattr(self, "mon_sub"):
            self.mon_sub.configure(text={"on": f"Live  ·  {port} at {self.baud_var.get()} baud",
                                         "wait": f"Waiting for {port}…"}.get(state, "Not connected"))

    # ===================== Monitor =====================
    def _build_monitor(self):
        page, actions, self.mon_sub = self._page("Serial monitor", "Not connected")
        self.autoscroll = tk.BooleanVar(value=True)
        self.ts_var = tk.BooleanVar(value=self.cfg.get("timestamps", False))
        self.hex_var = tk.BooleanVar(value=False)
        self.reconnect_var = tk.BooleanVar(value=True)
        self.dtr_var = tk.BooleanVar(value=False)
        self.rts_var = tk.BooleanVar(value=False)
        self.send_hex = tk.BooleanVar(value=False)
        for text, var in (("Autoscroll", self.autoscroll), ("Timestamps", self.ts_var), ("Hex", self.hex_var)):
            Chip(actions, text, var, bg=P["bg"]).pack(side="left", padx=(0, 6))
        self.find_var = tk.StringVar()
        self.find_entry = SearchEntry(actions, self.find_var, "Find in output", width=18, on_enter=self.find_text)
        self.find_entry.pack(side="left", padx=(8, 6))
        IconButton(actions, "\ue74d", lambda: self.mon.delete("1.0", "end"), "Clear", bg=P["bg"]).pack(side="left")
        IconButton(actions, ICONS["save"], self.save_log, "Save log", bg=P["bg"]).pack(side="left")
        menu = tk.Menu(self, tearoff=0, bg=P["card"], fg=P["text"], activebackground=P["sel"],
                       activeforeground=P["text"], selectcolor=P["accent"], bd=0, font=Fonts.ui)
        menu.add_checkbutton(label="Auto-reconnect", variable=self.reconnect_var)
        menu.add_checkbutton(label="Send as hex bytes", variable=self.send_hex)
        menu.add_separator()
        menu.add_checkbutton(label="DTR line", variable=self.dtr_var, command=self._apply_lines)
        menu.add_checkbutton(label="RTS line", variable=self.rts_var, command=self._apply_lines)
        menu.add_separator()
        menu.add_command(label="Reset board", command=self.reset_board)
        more = IconButton(actions, ICONS["more"], lambda: None, "More options", bg=P["bg"])
        more.bind("<Button-1>", lambda e: menu.tk_popup(e.x_root - 150, e.y_root + 14))
        more.pack(side="left")

        card = tk.Frame(page, bg=P["field"], highlightthickness=1, highlightbackground=P["border"])
        card.pack(fill="both", expand=True)
        bar = tk.Frame(card, bg=P["card"])
        bar.pack(side="bottom", fill="x")
        mf, self.mon = self._text(card, height=20)
        mf.pack(fill="both", expand=True)
        self.mon.tag_configure("found", background="#5a4a00")
        tk.Frame(bar, bg=P["border"], height=1).pack(fill="x")
        inner = tk.Frame(bar, bg=P["card"])
        inner.pack(fill="x", padx=12, pady=10)
        self.send_var = tk.StringVar()
        self.send_entry = SearchEntry(inner, self.send_var, "Message to send  -  Enter sends, ↑ ↓ for history",
                                      icon=False, on_enter=self.send)
        self.send_entry.pack(side="left", fill="x", expand=True)
        self.send_entry.e.configure(font=Fonts.mono)
        self.send_entry.e.bind("<Up>", lambda e: self._hist(-1))
        self.send_entry.e.bind("<Down>", lambda e: self._hist(1))
        eol = self.cfg.get("line_ending", "LF")
        self.eol_var = tk.StringVar(value=eol if eol in LINE_ENDINGS else "LF")
        ttk.Combobox(inner, textvariable=self.eol_var, values=list(LINE_ENDINGS), width=7,
                     state="readonly").pack(side="left", padx=8)
        ttk.Button(inner, text="Send", style="Accent.TButton", command=self.send).pack(side="left")

    # ===================== Plotter =====================
    def _build_plotter(self):
        page, actions, _ = self._page("Plotter", "Print numbers like  23.5   23.5,40   or   temp:23.5,hum:40  "
                                                 "- one reading per line")
        card = tk.Frame(page, bg=P["field"], highlightthickness=1, highlightbackground=P["border"])
        card.pack(fill="both", expand=True)
        self.plotter = Plotter(card)
        self.plotter.pack(fill="both", expand=True)
        Chip(actions, "Pause", self.plotter.paused, bg=P["bg"]).pack(side="left", padx=(0, 10))
        tk.Label(actions, text="Points", font=Fonts.ui_small, bg=P["bg"], fg=P["muted"]).pack(side="left")
        ttk.Spinbox(actions, from_=50, to=5000, increment=50, textvariable=self.plotter.points,
                    width=6).pack(side="left", padx=(6, 10))
        ttk.Button(actions, text="Clear", command=self.plotter.clear).pack(side="left")

    # ===================== Device =====================
    def _build_info(self):
        page, actions, _ = self._page("Device", "Chip details, memory map and how full everything is")
        self.deep_var = tk.BooleanVar(value=True)
        Switch(actions, "Deep scan", self.deep_var, bg=P["bg"]).pack(side="left", padx=(0, 14))
        self.part_btn = ttk.Button(actions, text="Save partition…", command=self.extract_partition)
        self.part_btn.pack(side="left", padx=(0, 8))
        ttk.Button(actions, text="Read device", style="Accent.TButton", command=self.read_info).pack(side="left")

        stats = ttk.Frame(page, style="Page.TFrame")
        stats.pack(fill="x", pady=(0, 14))
        self.stat_chip = StatCard(stats, ICONS["chip"], "Chip")
        self.stat_flash = StatCard(stats, ICONS["layers"], "Flash")
        self.stat_fw = StatCard(stats, ICONS["box"], "Firmware")
        self.stat_use = StatCard(stats, ICONS["plot"], "App slot used")
        for i, sc in enumerate((self.stat_chip, self.stat_flash, self.stat_fw, self.stat_use)):
            sc.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 12, 0))
            stats.columnconfigure(i, weight=1, uniform="stat")

        body = ttk.Frame(page, style="Page.TFrame")
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=4, uniform="b")
        body.columnconfigure(1, weight=9, uniform="b")
        body.rowconfigure(0, weight=1)

        props = self._card(body, "Properties", pad=(8, 6, 8, 8))
        props.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        self.info_tree = ttk.Treeview(props.body, columns=("v",), show="tree", height=10)
        self.info_tree.column("#0", width=px(78), stretch=False)
        self.info_tree.column("v", width=px(200), stretch=True)
        self.info_tree.tag_configure("key", foreground=P["muted"])
        self.info_tree.pack(fill="both", expand=True)

        mem = self._card(body, "Memory map", "Click a partition to see what's inside", pad=(8, 6, 8, 8))
        mem.grid(row=0, column=1, sticky="nsew")
        cols = ("type", "offset", "size", "used", "note")
        self.part_tree = ttk.Treeview(mem.body, columns=cols, show="tree headings", height=7)
        self.part_tree.heading("#0", text="PARTITION", anchor="w")
        for c, t, w in (("type", "TYPE", 108), ("offset", "OFFSET", 72), ("size", "SIZE", 68),
                        ("used", "USED", 112), ("note", "CONTENTS", 200)):
            self.part_tree.heading(c, text=t, anchor="w")
            self.part_tree.column(c, width=px(w), minwidth=px(w) if c != "note" else px(80),
                                  stretch=(c == "note"))
        self.part_tree.column("#0", width=px(92), stretch=False)
        self.part_tree.tag_configure("odd", background="#1a1e26")
        self.part_tree.tag_configure("boot", foreground=P["accent_hi"])
        self.part_tree.tag_configure("hot", foreground=P["warn"])
        self.part_tree.pack(fill="both", expand=True)
        self.part_tree.bind("<<TreeviewSelect>>", self._part_selected)
        ttk.Separator(mem.body).pack(fill="x", pady=(6, 0))
        df, self.detail = self._text(mem.body, height=7, font=Fonts.mono_small, bg=P["card"])
        df.pack(fill="both", expand=True)
        self._clear_info()

    # ===================== Flash =====================
    def _build_flash(self):
        page, actions, self.flash_sub = self._page("Flash & upload", "")
        self.flash_tab = page
        tk.Label(actions, text="Upload speed", font=Fonts.ui_small, bg=P["bg"], fg=P["muted"]).pack(side="left")
        self.flash_baud = tk.StringVar(value=self.cfg.get("flash_baud", "921600"))
        fb = ttk.Combobox(actions, textvariable=self.flash_baud, values=FLASH_BAUDS, width=9)
        fb.pack(side="left", padx=(8, 0))
        Tooltip(fb, "Lower it (e.g. 115200) if uploads fail on long or cheap USB cables")
        self.erase_btn = ttk.Button(actions, text="Erase flash…", style="Danger.TButton", command=self.erase_esp)
        self.erase_stm_btn = ttk.Button(actions, text="Erase chip…", style="Danger.TButton",
                                        command=self.erase_stm)
        holder = ttk.Frame(page, style="Page.TFrame")
        holder.pack(fill="both", expand=True)

        # ---- ESP32
        self.esp_flash = ttk.Frame(holder, style="Page.TFrame")
        fw = self._card(self.esp_flash, "Firmware", "Pick a build - addresses are filled in for you")
        fw.pack(fill="x", pady=(0, 12))
        self.esp_src_lbl = fw.sub
        for text, cmd, style in (("From Arduino IDE", lambda: self.load_arduino_build("ESP32"), "TButton"),
                                 ("PlatformIO / IDF…", self.load_pio_build, "TButton"),
                                 ("Folder…", self.load_build_folder, "Ghost.TButton"),
                                 ("Add file…", self.add_bin, "Ghost.TButton")):
            ttk.Button(fw.right, text=text, command=cmd, style=style).pack(side="left", padx=(6, 0))
        self.esp_tree = ttk.Treeview(fw.body, columns=("file", "kind"), show="tree headings", height=3)
        self.esp_tree.heading("#0", text="ADDRESS", anchor="w")
        self.esp_tree.heading("file", text="FILE", anchor="w")
        self.esp_tree.heading("kind", text="TYPE", anchor="w")
        self.esp_tree.column("#0", width=px(90), stretch=False)
        self.esp_tree.column("kind", width=px(110), stretch=False)
        self.esp_tree.tag_configure("odd", background="#1a1e26")
        self.esp_tree.pack(fill="x")
        ttk.Separator(fw.body).pack(fill="x", pady=(4, 10))
        row = ttk.Frame(fw.body)
        row.pack(fill="x")
        ttk.Button(row, text="Edit address", style="Ghost.TButton", command=self.edit_addr).pack(side="left")
        ttk.Button(row, text="Remove", style="Ghost.TButton", command=self.remove_bin).pack(side="left", padx=(4, 18))
        self.erase_all = tk.BooleanVar(value=False)
        self.reset_ota = tk.BooleanVar(value=True)
        Switch(row, "Erase everything first", self.erase_all).pack(side="left", padx=(0, 18))
        Switch(row, "Boot this firmware", self.reset_ota).pack(side="left")
        ttk.Button(row, text="Upload firmware", style="Accent.TButton", command=self.flash_esp).pack(side="right")

        fsf = self._card(self.esp_flash, "Files", "Put a folder (usually your sketch's data folder) onto the board",
                         pad=(18, 10, 18, 14))
        fsf.pack(fill="x", pady=(0, 12))
        g = fsf.body
        g.columnconfigure(0, weight=1)
        self.fs_dir = tk.StringVar(value=self.cfg.get("fs_dir", ""))
        fr = ttk.Frame(g)
        fr.grid(row=1, column=0, columnspan=4, sticky="we", pady=(0, 10))
        ttk.Label(fr, text="Folder", style="Field.TLabel").pack(side="left", padx=(0, 8))
        ttk.Entry(fr, textvariable=self.fs_dir).pack(side="left", fill="x", expand=True)
        ttk.Button(fr, text="Browse…", command=lambda: self._browse_dir(self.fs_dir)).pack(side="left", padx=(8, 0))
        r2 = ttk.Frame(g)
        r2.grid(row=2, column=0, columnspan=4, sticky="we")
        self.fs_type = tk.StringVar(value="LittleFS")
        ttk.Label(r2, text="Filesystem", style="Field.TLabel").pack(side="left", padx=(0, 8))
        Segmented(r2, ("LittleFS", "SPIFFS"), self.fs_type).pack(side="left", padx=(0, 18))
        ttk.Label(r2, text="Partition", style="Field.TLabel").pack(side="left", padx=(0, 8))
        self.fs_part = tk.StringVar(value="auto")
        self.fs_part_combo = ttk.Combobox(r2, textvariable=self.fs_part, values=("auto",), width=12)
        self.fs_part_combo.pack(side="left")
        ttk.Button(r2, text="Upload files", style="Accent.TButton", command=self.upload_fs).pack(side="right")
        ttk.Button(r2, text="Build image only…", style="Ghost.TButton",
                   command=lambda: self.upload_fs(save_only=True)).pack(side="right", padx=8)


        # ---- STM32
        self.stm_flash = ttk.Frame(holder, style="Page.TFrame")
        sc = self._card(self.stm_flash, "Connection", "How the computer talks to the chip")
        sc.pack(fill="x", pady=(0, 12))
        g = sc.body
        for c in range(3):
            g.columnconfigure(c, weight=1 if c == 0 else 0)
        self.stm_backend = tk.StringVar(value=self.cfg.get("stm_backend", STM_BACKENDS[0]))
        cb = self._field(g, "Method", lambda p: ttk.Combobox(p, textvariable=self.stm_backend,
                                                             values=STM_BACKENDS, state="readonly"), 0, 0)
        cb.bind("<<ComboboxSelected>>", lambda e: self._stm_hint())
        self.stm_target = tk.StringVar(value=self.cfg.get("stm_target", "auto"))
        self._field(g, "Chip (pyOCD target)", lambda p: ttk.Entry(p, textvariable=self.stm_target, width=18), 0, 1)
        self.stm_family = tk.StringVar(value="auto")
        self._field(g, "UART family", lambda p: ttk.Combobox(p, textvariable=self.stm_family, values=STM_FAMILIES,
                                                             width=7, state="readonly"), 0, 2, padx=(0, 0))
        self.under_reset = tk.BooleanVar(value=False)
        Switch(g, "Connect under reset", self.under_reset).grid(row=2, column=0, sticky="w")
        self.stm_hint_lbl = tk.Label(g, text="", font=Fonts.ui_small, bg=P["field"], fg=P["muted"],
                                     justify="left", anchor="w", padx=12, pady=7)
        self.stm_hint_lbl.grid(row=3, column=0, columnspan=3, sticky="we", pady=(10, 0))

        sf = self._card(self.stm_flash, "Firmware", ".bin, .hex or .elf")
        sf.pack(fill="x", pady=(0, 12))
        ttk.Button(sf.right, text="From Arduino IDE", command=lambda: self.load_arduino_build("STM32")).pack()
        g = sf.body
        g.columnconfigure(0, weight=1)
        self.stm_file = tk.StringVar(value=self.cfg.get("stm_file", ""))
        ttk.Label(g, text="File", style="Field.TLabel").grid(row=0, column=0, sticky="w")
        fr = ttk.Frame(g)
        fr.grid(row=1, column=0, sticky="we", pady=(3, 10))
        ttk.Entry(fr, textvariable=self.stm_file).pack(side="left", fill="x", expand=True)
        ttk.Button(fr, text="Browse…", command=lambda: self._browse_file(
            self.stm_file, [("Firmware", "*.bin *.hex *.elf"), ("All", "*.*")])).pack(side="left", padx=(8, 0))
        r = ttk.Frame(g)
        r.grid(row=2, column=0, sticky="we")
        ttk.Label(r, text="Address (.bin only)", style="Field.TLabel").pack(side="left", padx=(0, 8))
        self.stm_addr = tk.StringVar(value="0x08000000")
        ttk.Entry(r, textvariable=self.stm_addr, width=12).pack(side="left")
        ttk.Button(r, text="Upload firmware", style="Accent.TButton", command=self.flash_stm).pack(side="right")
        ttk.Button(r, text="Reset chip", command=self.reset_stm).pack(side="right", padx=8)


        # ---- AVR
        self.avr_flash = ttk.Frame(holder, style="Page.TFrame")
        af = self._card(self.avr_flash, "Arduino (AVR)", "Uno, Nano, Mega, Pro Mini through avrdude")
        af.pack(fill="x")
        ttk.Button(af.right, text="From Arduino IDE", command=lambda: self.load_arduino_build("Arduino AVR")).pack()
        g = af.body
        g.columnconfigure(0, weight=1)
        self.avr_board = tk.StringVar(value=self.cfg.get("avr_board", list(avr.BOARDS)[0]))
        self._field(g, "Board", lambda p: ttk.Combobox(p, textvariable=self.avr_board, values=list(avr.BOARDS),
                                                       width=36, state="readonly"), 0, 0, sticky="w")
        self.avr_file = tk.StringVar()
        ttk.Label(g, text="File (.hex)", style="Field.TLabel").grid(row=2, column=0, sticky="w")
        fr = ttk.Frame(g)
        fr.grid(row=3, column=0, sticky="we", pady=(3, 12))
        ttk.Entry(fr, textvariable=self.avr_file).pack(side="left", fill="x", expand=True)
        ttk.Button(fr, text="Browse…", command=lambda: self._browse_file(
            self.avr_file, [("Firmware", "*.hex *.bin")])).pack(side="left", padx=(8, 0))
        ttk.Button(g, text="Upload", style="Accent.TButton", command=self.flash_avr).grid(row=4, column=0, sticky="e")
        self._stm_hint()

    def _stm_hint(self):
        hints = {
            "stlink": "Wire SWDIO, SWCLK and GND (+3V3) to the ST-Link. Leave the chip on 'auto' - it is detected.",
            "uart": "USB-serial TX → PA10, RX → PA9. Set BOOT0 = 1, press reset, upload, then set BOOT0 back to 0.",
            "dfu": "Hold BOOT0, tap NRST, release BOOT0. Needs dfu-util and the WinUSB driver (install with Zadig).",
        }
        be = self._stm_backend()
        self.stm_hint_lbl.configure(text=hints.get(be, "Uses STM32CubeProgrammer (install it free from st.com)."))

    # ===================== Backup =====================
    def _build_backup(self):
        page, actions, _ = self._page("Backup & extract",
                                      "Pull firmware, files and saved settings off a board - or clone one board "
                                      "onto another")
        holder = ttk.Frame(page, style="Page.TFrame")
        holder.pack(fill="x")

        def tiles(parent, items):
            row = ttk.Frame(parent, style="Page.TFrame")
            row.pack(fill="x")
            for i, (icon, title, desc, cmd, primary) in enumerate(items):
                ActionTile(row, icon, title, desc, cmd, primary).grid(row=0, column=i, sticky="nsew",
                                                                     padx=(0 if i == 0 else 12, 0))
                row.columnconfigure(i, weight=1, uniform="t")
            return row

        self.bk_esp = ttk.Frame(holder, style="Page.TFrame")
        tiles(self.bk_esp, (
            (ICONS["download"], "Back up this board", "Read the entire flash to a .bin file and unpack firmware, "
             "files, saved settings and partitions.", self.backup_esp, True),
            (ICONS["folder"], "Unpack a dump", "Open a .bin you already have and extract everything inside it.",
             self.extract_existing, False),
            (ICONS["upload"], "Restore / clone", "Write a full dump back onto this board or a new one.",
             self.restore_esp, False)))
        self.extract_after = tk.BooleanVar(value=True)
        Switch(self.bk_esp, "Unpack after backing up", self.extract_after, bg=P["bg"],
               hint="Creates a folder with firmware, files/, NVS settings as JSON and every partition"
               ).pack(anchor="w", pady=(14, 0))

        self.bk_stm = ttk.Frame(holder, style="Page.TFrame")
        tiles(self.bk_stm, (
            (ICONS["download"], "Dump flash", "Save the chip's program as .bin and .hex (uses the connection "
             "method from the Flash page).", self.backup_stm, True),
            (ICONS["upload"], "Restore a dump", "Open the Flash page and upload the dumped .hex.",
             lambda: self.nb.select(3), False),
            (ICONS["info"], "Read-protected?", "Protected chips can't be read. Removing protection erases them.",
             lambda: None, False)))
        self.stm_trim = tk.BooleanVar(value=True)
        Switch(self.bk_stm, "Trim empty space at the end", self.stm_trim, bg=P["bg"]).pack(anchor="w", pady=(14, 0))

        self.bk_avr = ttk.Frame(holder, style="Page.TFrame")
        tiles(self.bk_avr, (
            (ICONS["download"], "Read flash", "Save the sketch (and bootloader) as an Intel .hex file.",
             self.backup_avr, True),
            (ICONS["save"], "Read EEPROM", "Save the EEPROM contents as .hex.", self.backup_avr_eeprom, False),
            (ICONS["upload"], "Restore", "Open the Flash page and upload the .hex.", lambda: self.nb.select(3),
             False)))

        res = self._card(page, "Last result", None, pad=(4, 4, 4, 4))
        res.pack(fill="both", expand=True, pady=(18, 10))
        rf, self.bk_text = self._text(res.body, height=8, font=Fonts.mono_small, bg=P["card"])
        rf.pack(fill="both", expand=True)
        self.bk_text.insert("end", "Nothing yet - results of a backup or unpack show up here.", "sys")
        ttk.Label(page, text="Firmware you extract is compiled machine code: you can re-flash or clone it, "
                             "but it can't be turned back into .ino / .cpp source.",
                  style="PageMuted.TLabel").pack(anchor="w")

    # ===================== Tools =====================
    def _build_tools(self):
        page, actions, _ = self._page("Tools", "BoardDesk finds these by itself - only set a path if one is "
                                               "missing and you need that feature")
        ttk.Button(actions, text="Check tools", style="Accent.TButton", command=self.check_tools).pack()
        card = self._card(page, "External programs")
        card.pack(fill="x", pady=(0, 12))
        g = card.body
        g.columnconfigure(1, weight=1)
        self.tool_avrdude = tk.StringVar(value=self.cfg.get("avrdude", ""))
        self.tool_cube = tk.StringVar(value=self.cfg.get("cube", ""))
        self.tool_dfu = tk.StringVar(value=self.cfg.get("dfu", ""))
        rows = (("avrdude", "Arduino AVR uploads", self.tool_avrdude),
                ("STM32CubeProgrammer", "Optional - every ST chip and connection", self.tool_cube),
                ("dfu-util", "STM32 USB DFU (Black Pill)", self.tool_dfu))
        for i, (name, desc, var) in enumerate(rows):
            lab = ttk.Frame(g)
            lab.grid(row=i, column=0, sticky="w", pady=8, padx=(0, 18))
            ttk.Label(lab, text=name, style="CardTitle.TLabel").pack(anchor="w")
            ttk.Label(lab, text=desc, style="Muted.TLabel").pack(anchor="w")
            ttk.Entry(g, textvariable=var).grid(row=i, column=1, sticky="we")
            ttk.Button(g, text="Browse…", command=lambda v=var: self._browse_file(
                v, [("Programs", "*.exe"), ("All", "*.*")])).grid(row=i, column=2, padx=(8, 0))
        packs = self._card(page, "STM32 support packs",
                           "F0/F1/F2/F3/F4/F7/G0/G4/L4/WB work out of the box. Other chips can use a CMSIS pack.")
        packs.pack(fill="x")
        ttk.Button(packs.right, text="Install pack for chip", command=self.install_pack).pack()
        ttk.Label(packs.body, text="Uses the 'Chip (pyOCD target)' from the Flash page, e.g. stm32l073rztx.",
                  style="Muted.TLabel").pack(anchor="w")

    # ======================================================================
    # thread plumbing
    # ======================================================================
    def ui(self, fn, *args):
        self.uiq.put((fn, args))

    def log(self, text, replace=False):
        self.ui(self._log, text, replace)

    def progress(self, done, total):
        self.ui(self._progress, done, total)

    def _log(self, text, replace):
        t = self.console
        last = t.get("end-2l", "end-1c").rstrip("\n") if t.index("end-1c") != "1.0" else ""
        same_bar = bool(PERCENT.search(text) and PERCENT.search(last) and text[:10] == last[:10])
        if last and (same_bar or (replace and PERCENT.search(last))):
            t.delete("end-2l", "end-1c")
        low = text.lower()
        tag = "err" if ("error" in low or "failed" in low or "fatal" in low) else (
            "warn" if "warning" in low else None)
        t.insert("end", text + "\n", tag)
        if not self.output_open:
            self.out_toggle.configure(text="Output  ▴  •", fg=P["accent"])
        if int(t.index("end").split(".")[0]) > 4000:
            t.delete("1.0", "1000.0")
        t.see("end")

    def _progress(self, done, total):
        self.pbar["value"] = 100 * done / total if total else 0

    def _pump(self):
        try:
            while True:
                fn, args = self.uiq.get_nowait()
                fn(*args)
        except queue.Empty:
            pass
        self._drain_serial()
        self.after(30, self._pump)

    def run_job(self, title, fn, port: str | None = None, done=None):
        """Run fn in a worker thread with stdout -> console. Frees the serial port first."""
        if self.busy:
            messagebox.showinfo("Busy", "Wait for the current job to finish.")
            return
        self.busy = True
        self.status_var.set(title + "…")
        self.pbar["value"] = 0
        reopen = bool(port and self.ser and self.ser_port == port)
        if reopen:
            self.want_connected = False
            self.close_serial()
            self._mon_sys(f"[monitor paused for: {title}]")
        self.toggle_output(True)
        self.log(f"=== {title} ===")

        def worker():
            w = ConsoleWriter(self)
            ok, result = True, None
            with contextlib.redirect_stdout(w), contextlib.redirect_stderr(w):
                try:
                    result = fn()
                except Exception as exc:
                    ok = False
                    print(f"ERROR: {exc}")
                    tb = traceback.format_exc().strip().splitlines()
                    logging.getLogger("boarddesk").debug("\n".join(tb))
            w.flush()
            self.ui(self._job_done, title, ok, reopen, port, done, result)

        threading.Thread(target=worker, daemon=True).start()

    def _job_done(self, title, ok, reopen, port, done, result):
        self.busy = False
        self.pbar["value"] = 100 if ok else 0
        self.status_var.set(f"{title}: {'done' if ok else 'FAILED - see tool output'}")
        if not ok:
            self.bell()
        if done and ok:
            done(result)
        if reopen:
            self.after(600, lambda: self.open_serial(port))

    # ======================================================================
    # ports / serial monitor
    # ======================================================================
    def refresh_ports(self, quiet=False):
        self.port_infos = portscan.scan()
        values = [p.display for p in self.port_infos]
        self.port_combo["values"] = values
        cur = self.port_var.get().split()[0] if self.port_var.get() else self.cfg.get("port", "")
        match = next((v for v in values if v.split()[0] == cur), None)
        if match:
            self.port_var.set(match)
        elif values:
            best = next((p for p in self.port_infos if p.family), self.port_infos[0])
            self.port_var.set(best.display)
            if not quiet:
                self._port_selected()
        else:
            self.port_var.set("")

    def _auto_refresh_ports(self):
        known = {p.device for p in self.port_infos}
        now = {p.device for p in portscan.scan()}
        if known != now and not self.busy:
            new = now - known
            self.refresh_ports(quiet=True)
            if new and not self.ser:
                pi = next(p for p in self.port_infos if p.device in new)
                self.port_var.set(pi.display)
                self._port_selected()
                self.status_var.set(f"New port: {pi.display}")
        if self.want_connected and not self.ser and self.reconnect_var.get():
            if self.ser_port in now:
                self.open_serial(self.ser_port, quiet=True)
        self.after(1000, self._auto_refresh_ports)

    def _port_selected(self, *_):
        pi = self.current_port_info()
        if pi and pi.family:
            self.family.set(pi.family)
            self._family_changed()

    def current_port(self) -> str | None:
        v = self.port_var.get()
        return v.split()[0] if v else None

    def current_port_info(self):
        p = self.current_port()
        return next((x for x in self.port_infos if x.device == p), None)

    def need_port(self) -> str | None:
        p = self.current_port()
        if not p:
            messagebox.showwarning("No port", "Plug the board in and choose its port at the top.")
        return p

    def toggle_connect(self):
        if self.ser or self.want_connected:
            self.want_connected = False
            self.close_serial()
            self._mon_sys("[disconnected]")
        else:
            port = self.need_port()
            if port:
                self.open_serial(port)

    def open_serial(self, port, quiet=False):
        try:
            baud = int(self.baud_var.get())
        except ValueError:
            messagebox.showerror("Baud", "Baud rate must be a number")
            return
        try:
            s = serial.Serial()
            s.port, s.baudrate, s.timeout = port, baud, 0.05
            s.dtr, s.rts = self.dtr_var.get(), self.rts_var.get()  # don't hold ESP32 in reset
            s.open()
        except Exception as exc:
            if not quiet:
                msg = str(exc)
                if "PermissionError" in msg or "Access is denied" in msg:
                    msg = (f"{port} is in use by another program (Arduino IDE monitor, PlatformIO, "
                           f"another BoardDesk window?). Close it and try again.")
                messagebox.showerror("Could not open port", msg)
            return
        self.ser, self.ser_port, self.want_connected = s, port, True
        self.decoder.reset()
        self._conn_ui("on")
        self._mon_sys(f"[connected to {port} @ {baud}]")
        threading.Thread(target=self._reader, args=(s,), daemon=True).start()

    def close_serial(self):
        s, self.ser = self.ser, None
        if s:
            try:
                s.close()
            except Exception:
                pass
        if not self.want_connected:
            self._conn_ui("off")

    def _reader(self, s):
        while self.ser is s:
            try:
                data = s.read(s.in_waiting or 1)
                if data:
                    self.rxq.put(data)
            except Exception:
                if self.ser is s:
                    self.rxq.put(None)
                return

    def _apply_baud(self):
        if self.ser:
            try:
                self.ser.baudrate = int(self.baud_var.get())
                self._mon_sys(f"[baud {self.baud_var.get()}]")
                self._conn_ui("on")
            except Exception as exc:
                messagebox.showerror("Baud", str(exc))

    def _apply_lines(self):
        if self.ser:
            self.ser.dtr, self.ser.rts = self.dtr_var.get(), self.rts_var.get()

    def _drain_serial(self):
        chunks = []
        lost = False
        try:
            while True:
                d = self.rxq.get_nowait()
                if d is None:
                    lost = True
                    break
                chunks.append(d)
        except queue.Empty:
            pass
        if chunks:
            self._show_rx(b"".join(chunks))
        elif self.rx_partial and time.time() - self.rx_partial_t > 0.15:
            self._insert_line(self.rx_partial, newline=False)
            self.rx_partial = ""
        if lost:
            port = self.ser_port
            self.close_serial()
            if self.reconnect_var.get():
                self._conn_ui("wait")
                self._mon_sys(f"[{port} disappeared - waiting for it to come back…]")
            else:
                self.want_connected = False
                self._conn_ui("off")
                self._mon_sys(f"[{port} lost]")

    def _show_rx(self, data: bytes):
        if self.hex_var.get():
            for i in range(0, len(data), 16):
                part = data[i:i + 16]
                txt = " ".join(f"{b:02X}" for b in part).ljust(48) + "  " + "".join(
                    chr(b) if 32 <= b < 127 else "." for b in part)
                self._insert_line(txt)
            return
        text = self.rx_partial + self.decoder.decode(data)
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        lines = text.split("\n")
        self.rx_partial = lines.pop()
        self.rx_partial_t = time.time()
        for line in lines:
            self._insert_line(line)
            self.plotter.add_line(ANSI.sub("", line))

    @staticmethod
    def _line_tag(line: str):
        s = line.lstrip()
        m = re.match(r"\[\s*\d+\]\[([EWIDV])\]", s)
        lvl = m.group(1) if m else (s[0] if len(s) > 2 and s[1:3] == " (" else None)
        if lvl == "E" or "Guru Meditation" in s or s.startswith("Backtrace") or "abort()" in s or "panic" in s.lower():
            return "err"
        if lvl == "W":
            return "warn"
        if lvl == "I":
            return "info"
        if lvl in ("D", "V"):
            return "dbg"
        if s.startswith(("rst:", "ets ", "ESP-ROM", "boot:", "load:", "entry ", "mode:", "configsip")):
            return "boot"
        return None

    def _insert_line(self, line: str, newline=True):
        line = ANSI.sub("", line)
        t = self.mon
        at_line_start = t.get("end-2c", "end-1c") in ("\n", "")
        if self.ts_var.get() and at_line_start:
            t.insert("end", time.strftime("%H:%M:%S.") + f"{int(time.time() * 1000) % 1000:03d} ", "ts")
        t.insert("end", line + ("\n" if newline else ""), self._line_tag(line))
        if int(t.index("end").split(".")[0]) > 20000:
            t.delete("1.0", "2000.0")
        if self.autoscroll.get():
            t.see("end")

    def _mon_sys(self, msg):
        if self.mon.get("end-2c", "end-1c") not in ("\n", ""):
            self.mon.insert("end", "\n")
        self.mon.insert("end", msg + "\n", "sys")
        self.mon.see("end")

    def send(self):
        txt = self.send_entry.value()
        if not self.ser:
            self._mon_sys("[not connected - press Connect first]")
            return
        try:
            if self.send_hex.get():
                data = bytes.fromhex(txt.replace("0x", "").replace(",", " "))
            else:
                data = txt.encode("utf-8") + LINE_ENDINGS[self.eol_var.get()]
            self.ser.write(data)
        except ValueError:
            messagebox.showerror("Hex", "Use hex bytes like: 01 A0 FF")
            return
        except Exception as exc:
            self._mon_sys(f"[send failed: {exc}]")
            return
        self.mon.insert("end", f"> {txt}\n", "tx")
        if self.autoscroll.get():
            self.mon.see("end")
        if txt and (not self.history or self.history[-1] != txt):
            self.history.append(txt)
        self.hist_i = len(self.history)
        self.send_entry.clear()

    def _hist(self, d):
        if not self.history:
            return
        self.send_entry._in()
        self.hist_i = max(0, min(len(self.history), self.hist_i + d))
        self.send_var.set(self.history[self.hist_i] if self.hist_i < len(self.history) else "")

    def find_text(self):
        t, q = self.mon, self.find_entry.value()
        t.tag_remove("found", "1.0", "end")
        if not q:
            return
        start, last = "1.0", None
        while True:
            pos = t.search(q, start, "end", nocase=True)
            if not pos:
                break
            end = f"{pos}+{len(q)}c"
            t.tag_add("found", pos, end)
            last, start = pos, end
        if last:
            self.autoscroll.set(False)
            t.see(last)

    def save_log(self):
        path = filedialog.asksaveasfilename(defaultextension=".txt", filetypes=[("Text", "*.txt")],
                                            initialfile=time.strftime("serial-%Y%m%d-%H%M%S.txt"))
        if path:
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.mon.get("1.0", "end"))

    def reset_board(self):
        fam = self.family.get()
        if fam == "STM32" and self.stm_backend.get().startswith("ST-Link"):
            self.reset_stm()
            return
        s = self.ser
        temp = None
        if not s:
            port = self.need_port()
            if not port:
                return
            try:
                temp = s = serial.Serial(port, 115200)
            except Exception as exc:
                messagebox.showerror("Reset", str(exc))
                return
        try:
            if fam == "Arduino AVR":
                s.dtr = True
                time.sleep(0.1)
                s.dtr = False
            else:  # ESP32 auto-reset circuit / USB-JTAG: EN low via RTS while DTR is high-level (IO0 free)
                s.dtr = False
                s.rts = True
                time.sleep(0.12)
                s.rts = False
                s.dtr = self.dtr_var.get()
                s.rts = self.rts_var.get()
        finally:
            if temp:
                temp.close()
        self._mon_sys("[reset]")

    def _family_changed(self):
        fam = self.family.get()
        pick = {"ESP32": 0, "STM32": 1, "Arduino AVR": 2}[fam]
        for i, f in enumerate((self.esp_flash, self.stm_flash, self.avr_flash)):
            f.pack(fill="both", expand=True) if i == pick else f.pack_forget()
        for i, f in enumerate((self.bk_esp, self.bk_stm, self.bk_avr)):
            f.pack(fill="x") if i == pick else f.pack_forget()
        self.part_btn.configure(state="normal" if fam == "ESP32" else "disabled")
        self.erase_btn.pack_forget()
        self.erase_stm_btn.pack_forget()
        if fam == "ESP32":
            self.erase_btn.pack(side="left", padx=(14, 0))
        elif fam == "STM32":
            self.erase_stm_btn.pack(side="left", padx=(14, 0))
        self.flash_sub.configure(text={
            "ESP32": "Upload firmware and files to an ESP32 - straight from your Arduino IDE or PlatformIO builds",
            "STM32": "Upload .bin / .hex / .elf over ST-Link, UART bootloader, USB DFU or CubeProgrammer",
            "Arduino AVR": "Upload a sketch .hex to classic Arduino boards"}[fam])
        self.stat_use.retitle("App slot used" if fam == "ESP32" else "Program size")
        self.stat_fw.retitle({"ESP32": "Firmware", "STM32": "Probe", "Arduino AVR": "Board"}[fam])

    # ======================================================================
    # Board info
    # ======================================================================
    def _clear_info(self):
        self.info_tree.delete(*self.info_tree.get_children())
        self.part_tree.delete(*self.part_tree.get_children())
        self.detail.delete("1.0", "end")
        for sc in (self.stat_chip, self.stat_flash, self.stat_fw, self.stat_use):
            sc.set("—", "Not read yet")
        self.detail.insert("end", "Connect the board, pick its port and press  Read device.", "sys")

    def _props(self, rows):
        for i, (k, v) in enumerate(rows):
            self.info_tree.insert("", "end", text=k, values=(v,), tags=("key",))

    def read_info(self):
        fam = self.family.get()
        deep = self.deep_var.get()
        if fam == "ESP32":
            port = self.need_port()
            if not port:
                return

            def job():
                with espb.EspSession(port, int(self.flash_baud.get()), self.progress) as s:
                    info = s.info()
                    for k, v in info.items():
                        print(f"{k}: {v}")
                    res = s.analyse(deep, log=print)
                    res["info"] = info
                    res["flash_size"] = s.flash_size()
                    res["boot_off"] = s.bootloader_offset
                    return res
            self.run_job("Reading ESP32", job, port, done=self.show_esp_info)
        elif fam == "STM32":
            self._stm_info(deep)
        else:
            self._avr_info()

    def show_esp_info(self, res):
        self._clear_info()
        self.detail.delete("1.0", "end")
        self.last_esp = res
        info, parts, total = res["info"], res["partitions"], res["flash_size"]
        bl = res.get("bootloader")
        app = next((p for p in parts if p.is_app and p.label == res.get("boot")), None)
        im = (app.extra.get("image") if app else None) or {}

        chip = str(info.get("Chip", "ESP32"))
        name, _, rest = chip.partition(" (")
        self.stat_chip.set(name, ("(" + rest) if rest else str(info.get("Crystal", "")))
        rows = [(k, v) for k, v in info.items() if k != "Chip"]
        if bl:
            rows.append(("Bootloader", f"{ep.human(bl['size'])}, for {bl['chip']}"))
        for k, label in (("project_name", "Project"), ("version", "Version"), ("build_date", "Built"),
                         ("idf_version", "ESP-IDF")):
            if im.get(k):
                rows.append((label, im[k] + (" " + im.get("build_time", "") if k == "build_date" else "")))
        self._props(rows)

        if not parts:
            self.stat_flash.set(ep.human(total), "No partition table - flash looks erased")
            self.stat_fw.set("None", "Nothing to boot")
            self.detail.insert("end", "No partition table at 0x8000 - the flash looks empty or erased.\n", "warn")
            return
        used_total = sum(p.used or 0 for p in parts) + (bl["size"] if bl else 0) + ep.PARTITION_TABLE_SIZE
        self.stat_flash.set(ep.human(total), f"{ep.human(used_total)} holds data", used_total / total if total else None)
        if im:
            self.stat_fw.set(im.get("project_name") or "Firmware",
                             " · ".join(x for x in (im.get("version", "")[:28], im.get("build_date", "")) if x))
        else:
            self.stat_fw.set("None", "No firmware in the boot slot")
        if app and app.used:
            frac = app.used / app.size
            self.stat_use.set(f"{frac * 100:.0f}%", f"{ep.human(app.used)} of {ep.human(app.size)}  ·  {app.label}",
                              frac)
        for i, p in enumerate(parts):
            tags = ["odd"] if i % 2 else []
            if p.label == res.get("boot"):
                tags.append("boot")
            elif p.used and p.size and p.used / p.size > 0.9:
                tags.append("hot")
            name = p.label + ("  ★" if p.label == res.get("boot") else "")
            self.part_tree.insert("", "end", iid=p.label, text=name, tags=tags, values=(
                f"{p.type_name} / {p.subtype_name}", f"0x{p.offset:x}", ep.human(p.size), usage_text(p.used, p.size),
                p.note))
        self.fs_part_combo["values"] = ["auto"] + [p.label for p in parts if p.fs_kind in ("spiffs", "littlefs")]
        layout_end = max(p.offset + p.size for p in parts)
        if layout_end > total:
            self.detail.insert("end", f"Warning: the partition table reaches {ep.human(layout_end)} but the chip "
                                      f"only has {ep.human(total)}.\n", "err")
        self.detail.insert("end", "★ marks the partition the board boots from. Click a row for details.", "sys")

    def _part_selected(self, *_):
        sel = self.part_tree.selection()
        if not sel or not self.last_esp:
            return
        p = next((x for x in self.last_esp["partitions"] if x.label == sel[0]), None)
        if not p:
            return
        d = self.detail
        d.delete("1.0", "end")
        d.insert("end", f"{p.label}: {p.type_name}/{p.subtype_name} at 0x{p.offset:x}, {ep.human(p.size)}\n", "info")
        if "image" in p.extra:
            for k, v in p.extra["image"].items():
                d.insert("end", f"  {k:<15} {v}\n")
        if "files" in p.extra:
            d.insert("end", f"  {len(p.extra['files'])} files:\n")
            for name, size in p.extra["files"]:
                d.insert("end", f"    {name:<50} {ep.human(size):>10}\n")
        if "nvs" in p.extra:
            for e in p.extra["nvs"]:
                v = e["value"]
                if isinstance(v, (bytes, bytearray)):
                    v = f"<{len(v)} bytes> {bytes(v[:24]).hex()}{'…' if len(v) > 24 else ''}"
                d.insert("end", f"  {e['namespace']:<16} {e['key']:<16} {e['type']:<7} {v}\n")
        if not self.deep_var.get() and not p.is_app:
            d.insert("end", "  (tick 'Deep scan' and read again to see what is inside)\n", "sys")

    def extract_partition(self):
        sel = self.part_tree.selection()
        if not sel or not self.last_esp:
            messagebox.showinfo("Partition", "Read the board info first, then click a partition.")
            return
        p = next(x for x in self.last_esp["partitions"] if x.label == sel[0])
        out = filedialog.askdirectory(title=f"Folder to save '{p.label}' into")
        port = self.current_port()
        if not out or not port:
            return

        def job():
            with espb.EspSession(port, int(self.flash_baud.get()), self.progress) as s:
                data = s.read(p.offset, p.size, show_progress=True)
            ep.export_partition(p, data, out, self.last_esp.get("boot"), log=print)
            return out
        self.run_job(f"Saving {p.label}", job, port, done=lambda o: os.startfile(o))

    # ---------------- STM32 info ----------------
    def _stm_backend(self):
        b = self.stm_backend.get()
        if b.startswith("ST-Link"):
            return "stlink"
        if b.startswith("UART"):
            return "uart"
        if b.startswith("USB DFU"):
            return "dfu"
        return {"CubeProgrammer - SWD": "cube-swd", "CubeProgrammer - UART": "cube-uart",
                "CubeProgrammer - USB DFU": "cube-usb"}[b]

    def _stm_mode(self):
        return "under-reset" if self.under_reset.get() else "attach"

    def _cube(self):
        c = _existing(self.tool_cube.get()) or stm.find_cube()
        if not c:
            raise RuntimeError("STM32CubeProgrammer not found. Install it from st.com (free) or use the "
                               "ST-Link (pyOCD) option, which needs nothing else.")
        return c

    def _dfu(self):
        d = _existing(self.tool_dfu.get()) or stm.find_dfu_util()
        if not d:
            raise RuntimeError("dfu-util not found. Download it (dfu-util.sourceforge.net), set its path on the "
                               "Tools tab, and install the WinUSB driver for the board with Zadig.")
        return d

    def _uart_family(self):
        f = self.stm_family.get()
        return None if f == "auto" else f

    def _stm_info(self, deep):
        be = self._stm_backend()
        port = self.current_port()
        if be == "stlink":
            def job():
                info = stm.stlink_info(self._stm_mode(), deep, self.progress, log=print)
                print(f"Found {info['name']} via {info.get('probe')}")
                return info
            self.run_job("Reading STM32 (ST-Link)", job, done=self.show_stm_info)
        elif be == "uart":
            if not self.need_port():
                return
            self.run_job("STM32 UART bootloader info", lambda: stm.uart_info(port, self._uart_family()), port,
                         done=lambda _: self._info_console_hint())
        elif be == "dfu":
            self.run_job("Listing DFU devices", lambda: stm.dfu_list(self._dfu(), print),
                         done=lambda _: self._info_console_hint())
        else:
            self.run_job("STM32CubeProgrammer connect", lambda: stm.cube_info(self._cube(), be, port, print), port,
                         done=lambda _: self._info_console_hint())

    def _info_console_hint(self):
        self._clear_info()
        self.detail.delete("1.0", "end")
        self.stat_chip.set("See output", "Details printed by the tool below")
        self.detail.insert("end", "This connection method prints chip details in the Tool output drawer.", "sys")
        self.toggle_output(True)

    def show_stm_info(self, info):
        self._clear_info()
        self.detail.delete("1.0", "end")
        self.last_stm = info
        size, used = info.get("flash_size"), info.get("used")
        self.stat_chip.set(info["name"].split(" (")[0],
                           f"ID 0x{info['dev_id']:03x} · rev 0x{info.get('rev', 0):04x}" if info.get("dev_id") else "")
        self.stat_flash.set(ep.human(size), f"{info['family']} family")
        self.stat_fw.retitle("Probe")
        self.stat_fw.set((info.get("probe") or "ST-Link")[:22], "Connected over SWD")
        self._props([("Chip", info["name"]), ("Device ID", f"0x{info['dev_id']:03x}" if info.get("dev_id") else "?"),
                     ("Revision", f"0x{info.get('rev', 0):04x}"), ("Family", info["family"]),
                     ("Flash", ep.human(size)), ("Probe", info.get("probe", "")),
                     ("pyOCD target", info.get("pyocd_target") or "?")])
        if used is not None and size:
            self.stat_use.set(f"{100 * used / size:.0f}%", f"{ep.human(used)} of {ep.human(size)}", used / size)
            self.detail.insert("end", "STM32 chips have no partition table - the program sits at 0x08000000.", "sys")
        elif info.get("error"):
            self.stat_use.set("Locked?", "Flash could not be read")
            self.detail.insert("end", info["error"] + "\n", "err")
        else:
            self.stat_use.set("—", "Turn on Deep scan to measure")

    # ---------------- AVR info ----------------
    def _avrdude(self):
        a = avr.find_avrdude(self.tool_avrdude.get())
        if not a:
            raise RuntimeError("avrdude not found. Install the 'Arduino AVR Boards' core in Arduino IDE, "
                               "or set the path to avrdude.exe on the Tools tab.")
        return a

    def _avr_info(self):
        port = self.need_port()
        if not port:
            return
        board = self.avr_board.get()
        deep = self.deep_var.get()

        def job():
            dude = self._avrdude()
            res = avr.info(dude, board, port, print)
            if deep:
                tmp = tempfile.mktemp(suffix=".hex")
                _data, used = avr.read_flash(dude, board, port, tmp, print)
                os.remove(tmp)
                res["used"] = used
            return res

        def done(res):
            self._clear_info()
            self.detail.delete("1.0", "end")
            _m, _p, _b, size, boot = avr.BOARDS[board]
            self.stat_chip.set(res["mcu"], f"signature {res['signature'] or '?'}")
            self.stat_flash.set(ep.human(size), f"{ep.human(boot)} bootloader")
            self.stat_fw.retitle("Board")
            self.stat_fw.set(board.split(" (")[0][:22], "avrdude")
            self._props([("Board", board), ("MCU", res["mcu"]), ("Signature", res["signature"] or "?"),
                         ("Flash", ep.human(size)), ("Bootloader", ep.human(boot))])
            if "used" in res:
                cap = size - boot
                self.stat_use.set(f"{100 * res['used'] / cap:.0f}%", f"{ep.human(res['used'])} of {ep.human(cap)}",
                                  res["used"] / cap)
        self.run_job("Reading Arduino", job, port, done=done)

    # ======================================================================
    # Flashing - ESP32
    # ======================================================================
    def _set_esp_rows(self, paths, source=""):
        boot_off = None
        for p in paths:
            if espb.classify_bin(p) == "bootloader":
                with open(p, "rb") as f:
                    head = f.read(64)
                img = ep.parse_image(lambda o, n: head[o:o + n])
                if img:
                    boot_off = BOOT_OFFSET_BY_CHIP.get(img["chip"], 0x0)
        if boot_off is None and self.last_esp:
            boot_off = self.last_esp.get("boot_off")
        self.esp_rows = espb.plan_from_files(paths, boot_off)
        if not self.esp_rows and paths:
            self.esp_rows = [(0x10000, p) for p in paths]
        self._refresh_esp_tree()
        self.esp_src_lbl.configure(text=source or f"{len(self.esp_rows)} file(s) selected")

    def _refresh_esp_tree(self):
        self.esp_tree.delete(*self.esp_tree.get_children())
        for i, (addr, path) in enumerate(self.esp_rows):
            self.esp_tree.insert("", "end", iid=str(i), text=f"0x{addr:x}", tags=("odd",) if i % 2 else (),
                                 values=(os.path.basename(path), espb.classify_bin(path)))

    def load_arduino_build(self, fam):
        prefixes = {"ESP32": ("esp32:",), "STM32": ("stmicroelectronics:stm32", "stm32duino", "stm32"),
                    "Arduino AVR": ("arduino:avr", "minicore", "megacore")}[fam]
        best = latest_arduino_build(prefixes)
        if not best:
            messagebox.showinfo("Arduino build", f"No {fam} build found. Press Verify (✓) in Arduino IDE once, "
                                                 "then try again.")
            return
        _t, folder, fqbn = best
        when = time.strftime("%d %b %H:%M", time.localtime(_t))
        source = f"From Arduino IDE ({fqbn.split(':')[2] if fqbn.count(':') >= 2 else fqbn}, built {when})"
        if fam == "ESP32":
            files = espb.find_build_outputs(folder)
            self._set_esp_rows(files, source)
        elif fam == "STM32":
            f = (glob.glob(os.path.join(folder, "*.ino.elf")) + glob.glob(os.path.join(folder, "*.ino.hex"))
                 + glob.glob(os.path.join(folder, "*.ino.bin")))
            self.stm_file.set(f[0])
            self.status_var.set(source)
        else:
            f = [x for x in glob.glob(os.path.join(folder, "*.ino.hex")) if "with_bootloader" not in x]
            self.avr_file.set(f[0] if f else "")
            self.status_var.set(source)

    def load_pio_build(self):
        d = filedialog.askdirectory(title="Pick your PlatformIO or ESP-IDF project folder")
        if not d:
            return
        builds = glob.glob(os.path.join(d, ".pio", "build", "*", "firmware.bin"))
        if builds:
            folder = os.path.dirname(max(builds, key=os.path.getmtime))
            self._set_esp_rows(espb.find_build_outputs(folder), f"PlatformIO env '{os.path.basename(folder)}'")
        elif os.path.exists(os.path.join(d, "build", "flasher_args.json")):
            self._set_esp_rows(espb.find_build_outputs(os.path.join(d, "build")), "ESP-IDF build")
        else:
            messagebox.showinfo("Build", "No build found in that project. Build it first "
                                         "(PlatformIO: ✓ Build, ESP-IDF: idf.py build).")

    def load_build_folder(self):
        d = filedialog.askdirectory(title="Folder with the .bin files")
        if d:
            files = espb.find_build_outputs(d) or glob.glob(os.path.join(d, "*.bin"))
            self._set_esp_rows(files, d)

    def add_bin(self):
        paths = filedialog.askopenfilenames(filetypes=[("Binary", "*.bin"), ("All", "*.*")])
        if paths:
            self._set_esp_rows([p for _, p in self.esp_rows] + list(paths))

    def remove_bin(self):
        sel = {int(i) for i in self.esp_tree.selection()}
        self.esp_rows = [r for i, r in enumerate(self.esp_rows) if i not in sel]
        self._refresh_esp_tree()

    def edit_addr(self):
        sel = self.esp_tree.selection()
        if not sel:
            return
        i = int(sel[0])
        win = tk.Toplevel(self, bg=C["bg"])
        win.title("Flash address")
        var = tk.StringVar(value=hex(self.esp_rows[i][0]))
        ttk.Entry(win, textvariable=var).pack(padx=12, pady=12)

        def ok():
            try:
                self.esp_rows[i] = (int(var.get(), 0), self.esp_rows[i][1])
            except ValueError:
                return
            self._refresh_esp_tree()
            win.destroy()
        ttk.Button(win, text="OK", command=ok).pack(pady=(0, 12))

    def flash_esp(self):
        port = self.need_port()
        if not port:
            return
        if not self.esp_rows:
            messagebox.showinfo("Firmware", "Pick firmware first (e.g. 'Use my last Arduino build').")
            return
        rows = list(self.esp_rows)
        erase, reset_ota, baud = self.erase_all.get(), self.reset_ota.get(), int(self.flash_baud.get())

        def job():
            items = list(rows)
            merged = any(espb.classify_bin(p) == "merged" for _, p in items)
            if reset_ota and not erase and not merged:
                otadata = None
                pt = next((p for a, p in items if espb.classify_bin(p) == "partitions"), None)
                if pt:
                    with open(pt, "rb") as f:
                        parts = ep.parse_partition_table(f.read(0xC00))
                else:
                    with espb.EspSession(port, baud) as s:
                        parts = ep.parse_partition_table(s.read(0x8000, 0xC00))
                otadata = next((p for p in parts if p.type == 1 and p.subtype == 0), None)
                if otadata:
                    blank = os.path.join(tempfile.gettempdir(), "boarddesk_otadata_blank.bin")
                    with open(blank, "wb") as f:
                        f.write(b"\xff" * otadata.size)
                    items.append((otadata.offset, blank))
                    print(f"Will reset OTA selection (otadata @ 0x{otadata.offset:x}) so the new firmware boots")
            espb.write_flash(port, baud, sorted(items), erase_all=erase)
        self.run_job("Uploading ESP32 firmware", job, port)

    def upload_fs(self, save_only=False):
        src = self.fs_dir.get()
        if not src or not os.path.isdir(src):
            messagebox.showinfo("Files", "Choose the folder whose files should go on the board "
                                         "(usually the 'data' folder next to your sketch).")
            return
        self.cfg["fs_dir"] = src
        kind, want = self.fs_type.get(), self.fs_part.get()
        port = self.current_port()
        if not save_only and not self.need_port():
            return
        out_path = None
        if save_only:
            out_path = filedialog.asksaveasfilename(defaultextension=".bin", initialfile=f"{kind.lower()}.bin")
            if not out_path:
                return
        baud = int(self.flash_baud.get())
        last = self.last_esp

        def job():
            parts = None
            if port and not save_only:
                with espb.EspSession(port, baud) as s:
                    parts = ep.parse_partition_table(s.read(0x8000, 0xC00))
            elif last:
                parts = last["partitions"]
            target = None
            if parts:
                fs_parts = [p for p in parts if p.fs_kind in ("spiffs", "littlefs")]
                target = next((p for p in fs_parts if p.label == want), fs_parts[0] if fs_parts else None)
                if not target:
                    raise RuntimeError("The board's partition table has no SPIFFS/LittleFS partition. Pick a "
                                       "partition scheme with SPIFFS in Arduino IDE (Tools > Partition Scheme).")
            size = target.size if target else 0x160000
            print(f"Building {kind} image of {ep.human(size)} from {src}")
            img = ep.littlefs_build(src, size) if kind == "LittleFS" else espb.spiffs_build(src, size)
            path = out_path or os.path.join(tempfile.gettempdir(), "boarddesk_fs.bin")
            with open(path, "wb") as f:
                f.write(img)
            if save_only:
                print(f"Saved {path}" + (f" (flash it at 0x{target.offset:x})" if target else ""))
                return
            print(f"Writing to partition '{target.label}' at 0x{target.offset:x}")
            espb.write_flash(port, baud, [(target.offset, path)])
        self.run_job("Uploading files" if not save_only else "Building filesystem image", job, port)

    def erase_esp(self):
        port = self.need_port()
        if port and messagebox.askyesno("Erase", "Erase the WHOLE flash? Firmware, files and saved settings "
                                                  "(WiFi etc.) will be gone. Back it up first if unsure."):
            self.run_job("Erasing flash", lambda: espb.erase_flash(port, int(self.flash_baud.get())), port)

    # ======================================================================
    # Flashing - STM32
    # ======================================================================
    def _resolve_pyocd_target(self):
        t = self.stm_target.get().strip()
        if t and t != "auto":
            return t
        print("Detecting chip…")
        with stm._session(connect_mode=self._stm_mode()) as session:
            info = stm.stlink_identify(session.target)
        if not info.get("pyocd_target"):
            raise RuntimeError("Unknown chip. Type its pyOCD target name (e.g. stm32f411ceux) in 'pyOCD target'.")
        print(f"Chip: {info['name']} -> pyOCD target '{info['pyocd_target']}'")
        return info["pyocd_target"]

    def flash_stm(self):
        path = self.stm_file.get()
        if not os.path.isfile(path):
            messagebox.showinfo("Firmware", "Choose a .bin, .hex or .elf file first.")
            return
        try:
            addr = int(self.stm_addr.get(), 0)
        except ValueError:
            messagebox.showerror("Address", "Address must look like 0x08000000")
            return
        be, port = self._stm_backend(), self.current_port()
        self.cfg["stm_file"] = path

        def job():
            if be == "stlink":
                stm.stlink_flash(path, self.stm_target.get(), addr,
                                 "under-reset" if self.under_reset.get() else "halt", self.progress, print)
            elif be == "uart":
                fw = path
                if not path.lower().endswith(".bin"):
                    fw = self._to_bin(path)
                stm.uart_write(port, self._uart_family(), fw, address=addr)
                print("Done. Set BOOT0 back to 0 and press reset to run it.")
            elif be == "dfu":
                stm.dfu_write(self._dfu(), path if path.endswith(".bin") else self._to_bin(path), print, addr)
            else:
                stm.cube_write(self._cube(), be, port, path, print, addr)
        self.run_job("Uploading STM32 firmware", job, port if be in ("uart", "cube-uart") else None)

    @staticmethod
    def _to_bin(path):
        """hex/elf -> bin for tools that only take raw binaries."""
        out = os.path.join(tempfile.gettempdir(), "boarddesk_stm32.bin")
        if path.lower().endswith(".hex"):
            from intelhex import IntelHex
            ih = IntelHex(path)
            ih.tobinfile(out)
            return out
        raise RuntimeError("This connection needs a .bin or .hex file (Arduino makes both).")

    def erase_stm(self):
        if not messagebox.askyesno("Erase", "Erase the whole STM32 flash?"):
            return
        be, port = self._stm_backend(), self.current_port()

        def job():
            if be == "stlink":
                stm.stlink_erase(self.stm_target.get(), "under-reset" if self.under_reset.get() else "halt", print)
            elif be == "uart":
                stm.uart_run(["-p", port, "-e"])
            elif be.startswith("cube"):
                stm.run_cli([self._cube(), "-c", *stm.cube_port_arg(be, port), "-e", "all"], print)
            else:
                raise RuntimeError("Erase over DFU: just upload - dfu-util erases what it writes.")
        self.run_job("Erasing STM32", job, port if be in ("uart", "cube-uart") else None)

    def reset_stm(self):
        if self._stm_backend() == "stlink":
            self.run_job("Resetting STM32", stm.stlink_reset)
        else:
            messagebox.showinfo("Reset", "Press the board's reset button (after setting BOOT0 back to 0).")

    def install_pack(self):
        t = self.stm_target.get().strip()

        def job():
            target = t if t and t != "auto" else self._resolve_pyocd_target()
            if stm.pyocd_has_target(target):
                print(f"'{target}' is already supported.")
            else:
                stm.pyocd_install_pack(target)
                print(f"Installed support for {target}.")
        self.run_job("Installing pyOCD pack", job)

    # ======================================================================
    # Flashing - AVR
    # ======================================================================
    def flash_avr(self):
        port = self.need_port()
        path = self.avr_file.get()
        if not port:
            return
        if not os.path.isfile(path):
            messagebox.showinfo("Firmware", "Choose a .hex file first.")
            return
        board = self.avr_board.get()
        self.run_job("Uploading to Arduino", lambda: avr.write_flash(self._avrdude(), board, port, path, print), port)

    # ======================================================================
    # Backup / extract
    # ======================================================================
    def _bk_show(self, text):
        self.bk_text.delete("1.0", "end")
        self.bk_text.insert("end", text)

    def backup_esp(self):
        port = self.need_port()
        if not port:
            return
        path = filedialog.asksaveasfilename(defaultextension=".bin", filetypes=[("Flash dump", "*.bin")],
                                            initialfile=time.strftime("esp32-backup-%Y%m%d-%H%M.bin"))
        if not path:
            return
        extract = self.extract_after.get()
        baud = int(self.flash_baud.get())

        def job():
            with espb.EspSession(port, baud, self.progress) as s:
                size = s.flash_size()
                print(f"{s.chip_name}: reading {ep.human(size)} - this takes a while "
                      f"(~{size // 90_000 + 5}s at 921600 baud)…")
                data = s.read(0, size, show_progress=True)
            with open(path, "wb") as f:
                f.write(data)
            print(f"Saved {path}")
            if extract:
                out = os.path.splitext(path)[0] + "_unpacked"
                ep.extract_dump(data, out, log=print)
                return out
            return os.path.dirname(path)
        self.run_job("Backing up ESP32 flash", job, port, done=self._after_extract)

    def _after_extract(self, out):
        readme = os.path.join(out, "README.txt")
        if os.path.exists(readme):
            with open(readme, encoding="utf-8") as f:
                self._bk_show(f.read())
        os.startfile(out)

    def extract_existing(self):
        path = filedialog.askopenfilename(filetypes=[("Flash dump", "*.bin"), ("All", "*.*")])
        if not path:
            return

        def job():
            with open(path, "rb") as f:
                data = f.read()
            out = os.path.splitext(path)[0] + "_unpacked"
            ep.extract_dump(data, out, log=print)
            return out
        self.run_job("Unpacking dump", job, done=self._after_extract)

    def restore_esp(self):
        port = self.need_port()
        if not port:
            return
        path = filedialog.askopenfilename(filetypes=[("Full flash dump", "*.bin")])
        if not path:
            return
        with open(path, "rb") as f:
            head = f.read(0x9000)
        if head[0x8000:0x8002] != b"\xaa\x50":
            if not messagebox.askyesno("Restore", "This file doesn't look like a full-flash dump (no partition "
                                                  "table at 0x8000). Write it at 0x0 anyway?"):
                return
        if not messagebox.askyesno("Restore", f"Overwrite the board with {os.path.basename(path)}?\n"
                                              "Everything currently on it will be replaced."):
            return
        self.run_job("Restoring dump", lambda: espb.write_flash(port, int(self.flash_baud.get()), [(0, path)]), port)

    def backup_stm(self):
        path = filedialog.asksaveasfilename(defaultextension=".bin", filetypes=[("Binary", "*.bin")],
                                            initialfile=time.strftime("stm32-backup-%Y%m%d-%H%M.bin"))
        if not path:
            return
        be, port, trim = self._stm_backend(), self.current_port(), self.stm_trim.get()

        def job():
            if be == "stlink":
                data, info = stm.stlink_dump(None, self._stm_mode(), self.progress)
                print(f"{info['name']}: read {ep.human(len(data))}")
            else:
                size = (self.last_stm or {}).get("flash_size") or 0x20000
                print(f"Reading {ep.human(size)} (read board info with ST-Link first to know the exact size)")
                if be == "uart":
                    stm.uart_read(port, self._uart_family(), size, path)
                elif be == "dfu":
                    stm.dfu_read(self._dfu(), size, path, print)
                else:
                    stm.cube_read(self._cube(), be, port, size, path, print)
                with open(path, "rb") as f:
                    data = f.read()
            used = stm.used_size(data)
            if trim:
                data = data[:(used + 1023) // 1024 * 1024]
            with open(path, "wb") as f:
                f.write(data)
            hex_path = os.path.splitext(path)[0] + ".hex"
            with open(hex_path, "w") as f:
                f.write(stm.bin_to_ihex(data))
            print(f"Program size {ep.human(used)}. Saved {path} and {hex_path}")
            return os.path.dirname(path)
        self.run_job("Dumping STM32 flash", job, port if be in ("uart", "cube-uart") else None,
                     done=lambda d: os.startfile(d))

    def backup_avr(self):
        port = self.need_port()
        if not port:
            return
        path = filedialog.asksaveasfilename(defaultextension=".hex", filetypes=[("Intel HEX", "*.hex")],
                                            initialfile=time.strftime("arduino-backup-%Y%m%d-%H%M.hex"))
        if path:
            board = self.avr_board.get()
            self.run_job("Reading Arduino flash",
                         lambda: avr.read_flash(self._avrdude(), board, port, path, print), port)

    def backup_avr_eeprom(self):
        port = self.need_port()
        if not port:
            return
        path = filedialog.asksaveasfilename(defaultextension=".hex", initialfile="eeprom.hex")
        if path:
            board = self.avr_board.get()
            self.run_job("Reading EEPROM", lambda: avr.read_eeprom(self._avrdude(), board, port, path, print), port)

    # ======================================================================
    # Tools
    # ======================================================================
    def check_tools(self):
        def job():
            import esptool
            import pyocd
            print(f"esptool {esptool.__version__} (built in)")
            print(f"pyOCD {pyocd.__version__} (built in) - ST-Link / CMSIS-DAP / J-Link")
            print("stm32loader (built in) - STM32 UART bootloader")
            try:
                import littlefs
                print(f"littlefs {getattr(littlefs, '__version__', '')} (built in)")
            except ImportError:
                print("littlefs MISSING - pip install littlefs-python")
            for name, path in (("avrdude", avr.find_avrdude(self.tool_avrdude.get())),
                               ("STM32_Programmer_CLI", _existing(self.tool_cube.get()) or stm.find_cube()),
                               ("dfu-util", _existing(self.tool_dfu.get()) or stm.find_dfu_util()),
                               ("mkspiffs", espb.find_tool("mkspiffs"))):
                print(f"{name}: {path or 'not found'}")
            try:
                probes = stm.list_probes()
                print("Debug probes: " + (", ".join(d for _, d in probes) if probes else "none connected"))
            except Exception as exc:
                print(f"Debug probes: {exc}")
        self.run_job("Checking tools", job)

    def _browse_dir(self, var):
        d = filedialog.askdirectory()
        if d:
            var.set(d)

    def _browse_file(self, var, types):
        f = filedialog.askopenfilename(filetypes=types)
        if f:
            var.set(f)


def main():
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    try:  # own taskbar identity, so Windows shows our icon rather than Python's
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("BoardDesk.App")
    except Exception:
        pass
    app = App()
    app.mainloop()
