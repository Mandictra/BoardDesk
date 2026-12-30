"""Talking to a live ESP32-family board through esptool (in-process)."""
from __future__ import annotations

import glob
import os
import shutil
import subprocess
import tempfile

from . import espparse as ep

FLASH_VENDORS = {0xC8: "GigaDevice", 0xEF: "Winbond", 0x20: "XMC/Micron", 0x68: "Boya",
                 0x5E: "Zbit", 0x0B: "XTX", 0x85: "Puya", 0x1C: "EON", 0xC2: "Macronix",
                 0x9D: "ISSI", 0xA1: "Fudan", 0x46: "FMD"}


def esptool_run(args: list[str]):
    """Run an esptool command in this process (works in a frozen .exe too).
    Output goes to sys.stdout, which the GUI redirects into its console."""
    import esptool
    try:
        esptool.main(args)
    except SystemExit as e:
        if e.code not in (0, None):
            raise RuntimeError(f"esptool exited with code {e.code}")


class EspSession:
    """with EspSession(port) as s: s.info(); s.read(off, n)"""

    def __init__(self, port: str, baud: int = 921600, progress=None):
        self.port = port
        self.baud = baud
        self.progress = progress or (lambda done, total: None)
        self.esp = None

    def __enter__(self):
        from esptool.cmds import detect_chip
        esp = detect_chip(self.port, 115200, "default-reset")
        self.rom = esp
        self.esp = esp.run_stub()
        if self.baud > 115200:
            try:
                self.esp.change_baud(self.baud)
            except Exception:
                pass  # native USB or adapter that cannot go faster: fine
        try:
            from esptool.cmds import attach_flash
            attach_flash(self.esp)
        except Exception:
            pass
        return self

    def __exit__(self, *exc):
        try:
            self.esp.hard_reset()
        except Exception:
            pass
        try:
            self.esp._port.close()
        except Exception:
            pass

    @property
    def chip_name(self) -> str:
        return self.esp.CHIP_NAME

    @property
    def bootloader_offset(self) -> int:
        return getattr(self.esp, "BOOTLOADER_FLASH_OFFSET", 0x1000)

    def flash_size(self) -> int:
        from esptool.cmds import detect_flash_size, flash_size_bytes
        size = detect_flash_size(self.esp)
        return flash_size_bytes(size) if size else 4 * 1024 * 1024

    def info(self) -> dict:
        e = self.esp
        out = {"Chip": e.get_chip_description()}

        def attempt(label, fn):
            try:
                out[label] = fn()
            except Exception as exc:  # not every chip implements everything
                out[label] = f"n/a ({exc.__class__.__name__})"

        attempt("Features", lambda: ", ".join(e.get_chip_features()))
        attempt("Crystal", lambda: f"{e.get_crystal_freq()} MHz")

        def mac():
            m = e.read_mac("BASE_MAC")
            return ":".join(f"{b:02x}" for b in m) if m else "?"
        attempt("MAC", mac)

        def flash():
            fid = e.flash_id()
            mfg = fid & 0xFF
            dev = ((fid >> 8) & 0xFF) << 8 | (fid >> 16) & 0xFF
            return f"{ep.human(self.flash_size())}  ({FLASH_VENDORS.get(mfg, f'vendor 0x{mfg:02x}')}, id 0x{dev:04x})"
        attempt("Flash", flash)
        out["Bootloader offset"] = f"0x{self.bootloader_offset:x}"
        out["Port"] = self.port
        return out

    def read(self, offset: int, length: int, show_progress: bool = False) -> bytes:
        # esptool's progress_fn signature varies between versions (2 or 3 args);
        # only (done, total) matters to us, so swallow any extras.
        cb = (lambda done, total, *_: self.progress(done, total)) if show_progress else None
        return self.esp.read_flash(offset, length, cb)

    # -------- high level --------
    def analyse(self, deep: bool, log=print) -> dict:
        table = self.read(ep.PARTITION_TABLE_OFFSET, ep.PARTITION_TABLE_SIZE)
        parts = ep.parse_partition_table(table)
        boot = None
        bl = ep.parse_image(lambda o, n: self.read(self.bootloader_offset + o, n), limit=0x8000)
        if parts:
            otadata = next((p for p in parts if p.type == 1 and p.subtype == 0), None)
            od = self.read(otadata.offset, 0x2000) if otadata else None
            boot = ep.active_app(parts, od)
            for i, p in enumerate(parts):
                log(f"Scanning {p.label} ({i + 1}/{len(parts)})...")
                self.progress(i, len(parts))
                ep.analyse_partition(p, lambda o, n, base=p.offset: self.read(base + o, n), deep, log)
            self.progress(1, 1)
        return {"partitions": parts, "boot": boot, "bootloader": bl}


def flash_args_common(port: str, baud: int) -> list[str]:
    return ["--chip", "auto", "-p", port, "-b", str(baud)]


def write_flash(port: str, baud: int, items: list[tuple[int, str]], erase_all: bool = False):
    args = flash_args_common(port, baud) + ["write-flash"]
    if erase_all:
        args.append("--erase-all")
    for addr, path in items:
        args += [hex(addr), path]
    esptool_run(args)


def erase_flash(port: str, baud: int):
    esptool_run(flash_args_common(port, baud) + ["erase-flash"])


def erase_region(port: str, baud: int, offset: int, size: int):
    esptool_run(flash_args_common(port, baud) + ["erase-region", hex(offset), hex(size)])


# ---------------------------------------------------------------------------
# Working out what to flash from a build folder
# ---------------------------------------------------------------------------
def classify_bin(path: str) -> str:
    """'merged' / 'bootloader' / 'partitions' / 'app' / 'fs' / 'unknown'"""
    with open(path, "rb") as f:
        head = f.read(0x9000)
    name = os.path.basename(path).lower()
    if len(head) > 0x8002 and head[0x8000:0x8002] == b"\xaa\x50" and (head[0] == 0xE9 or head[0x1000] == 0xE9):
        return "merged"
    if head[:2] == b"\xaa\x50":
        return "partitions"
    if head[:1] == b"\xe9":
        if "bootloader" in name:
            return "bootloader"
        return "app"
    if "littlefs" in name or "spiffs" in name or b"littlefs" in head[:8192]:
        return "fs"
    return "unknown"


def plan_from_files(paths: list[str], bootloader_offset: int | None) -> list[tuple[int, str]]:
    """Guess flash addresses for a set of build outputs (Arduino IDE export,
    PlatformIO .pio/build/<env>, ESP-IDF build/). bootloader_offset None means
    'not known yet' -> the caller re-plans once the chip has been detected."""
    plan = []
    boot_off = 0x1000 if bootloader_offset is None else bootloader_offset
    app_off = 0x10000
    for p in paths:
        kind = classify_bin(p)
        if kind == "merged":
            return [(0x0, p)]
        if kind == "partitions":
            with open(p, "rb") as f:
                parts = ep.parse_partition_table(f.read(0xC00))
            apps = [x for x in parts if x.is_app]
            if apps:
                app_off = min(apps, key=lambda x: (x.subtype != 0, x.subtype, x.offset)).offset
    for p in paths:
        kind = classify_bin(p)
        if kind == "bootloader":
            plan.append((boot_off, p))
        elif kind == "partitions":
            plan.append((0x8000, p))
        elif kind == "app":
            plan.append((app_off, p))
    # boot_app0.bin (Arduino) selects ota_0 on first boot
    for p in paths:
        if os.path.basename(p).lower() == "boot_app0.bin":
            plan.append((0xE000, p))
    return sorted(plan)


def find_build_outputs(folder: str) -> list[str]:
    pats = ["*.merged.bin", "*.ino.bin", "*.ino.bootloader.bin", "*.ino.partitions.bin",
            "firmware.bin", "bootloader.bin", "partitions.bin", "partition-table.bin",
            "bootloader/bootloader.bin", "partition_table/partition-table.bin"]
    found = []
    for pat in pats:
        found += glob.glob(os.path.join(folder, pat))
    merged = [f for f in found if f.endswith(".merged.bin")]
    if merged:
        return merged[:1]
    # ESP-IDF: app is <project>.bin next to the build folder's flasher_args.json
    if os.path.exists(os.path.join(folder, "flasher_args.json")):
        import json
        with open(os.path.join(folder, "flasher_args.json")) as f:
            fa = json.load(f)
        return [os.path.join(folder, v) for v in fa.get("flash_files", {}).values()]
    return sorted(set(found))


# ---------------------------------------------------------------------------
# SPIFFS image creation via mkspiffs (if the user has it from Arduino/PIO)
# ---------------------------------------------------------------------------
def find_tool(name: str, extra_dirs: list[str] = ()) -> str | None:
    from .paths import portable_tools_dir
    local = portable_tools_dir()
    found = shutil.which(name, path=local) if local else None
    found = found or shutil.which(name)
    if found:
        return found
    home = os.path.expanduser("~")
    roots = [*([local] if local else []),
             os.path.join(home, ".platformio", "packages"),
             os.path.join(os.environ.get("LOCALAPPDATA", ""), "Arduino15", "packages"),
             *extra_dirs]
    for root in roots:
        hits = glob.glob(os.path.join(root, "**", name + ".exe"), recursive=True) + \
               glob.glob(os.path.join(root, "**", name), recursive=True)
        hits = [h for h in hits if os.path.isfile(h)]
        if hits:
            return sorted(hits)[-1]
    return None


def spiffs_build(src_dir: str, size: int) -> bytes:
    tool = find_tool("mkspiffs")
    if not tool:
        raise RuntimeError("Building SPIFFS images needs mkspiffs (comes with the Arduino ESP32 "
                           "core or PlatformIO). Easier: switch your sketch to LittleFS - it is "
                           "the default in Arduino-ESP32 and BoardDesk builds it by itself.")
    out = tempfile.mktemp(suffix=".spiffs.bin")
    r = subprocess.run([tool, "-c", src_dir, "-b", "4096", "-p", "256", "-s", str(size), out],
                       capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stdout + r.stderr)
    with open(out, "rb") as f:
        data = f.read()
    os.remove(out)
    return data

