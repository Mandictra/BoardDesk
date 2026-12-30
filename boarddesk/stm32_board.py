"""STM32 support.

Backends
  stlink  - ST-Link / J-Link / CMSIS-DAP over SWD, via pyOCD (pip, no install)
  uart    - built-in ROM bootloader over a USB-serial adapter (BOOT0 = 1), via stm32loader
  dfu     - USB DFU (Black Pill etc., BOOT0 = 1), via dfu-util if installed
  cube    - STM32CubeProgrammer CLI if installed (handles everything ST makes)
"""
from __future__ import annotations

import glob
import os
import shutil
import struct
import subprocess
import time

FLASH_BASE = 0x08000000

# dev_id -> (name, family, flash-size register, suggested pyOCD target)
DEVICES = {
    0x412: ("STM32F10x low-density", "F1", 0x1FFFF7E0, "stm32f103rc"),
    0x410: ("STM32F10x medium-density (Blue Pill F103C8/CB)", "F1", 0x1FFFF7E0, "stm32f103rc"),
    0x414: ("STM32F10x high-density", "F1", 0x1FFFF7E0, "stm32f103rc"),
    0x430: ("STM32F10x XL-density", "F1", 0x1FFFF7E0, "stm32f103rc"),
    0x418: ("STM32F105/107 connectivity line", "F1", 0x1FFFF7E0, "stm32f103rc"),
    0x420: ("STM32F100 value line", "F1", 0x1FFFF7E0, "stm32f103rc"),
    0x444: ("STM32F03x", "F0", 0x1FFFF7CC, "stm32f051"),
    0x445: ("STM32F04x / F070x6", "F0", 0x1FFFF7CC, "stm32f051"),
    0x440: ("STM32F05x / F030x8", "F0", 0x1FFFF7CC, "stm32f051"),
    0x448: ("STM32F07x", "F0", 0x1FFFF7CC, "stm32f051"),
    0x442: ("STM32F09x / F030xC", "F0", 0x1FFFF7CC, "stm32f051"),
    0x422: ("STM32F30x / F358", "F3", 0x1FFFF7CC, "stm32f103rc"),
    0x438: ("STM32F334 / F303x6/8", "F3", 0x1FFFF7CC, "stm32f103rc"),
    0x439: ("STM32F301 / F302x6/8", "F3", 0x1FFFF7CC, "stm32f103rc"),
    0x446: ("STM32F303xD/E", "F3", 0x1FFFF7CC, "stm32f103rc"),
    0x411: ("STM32F2xx", "F2", 0x1FFF7A22, "stm32f207zgtx"),
    0x413: ("STM32F405/407/415/417", "F4", 0x1FFF7A22, "stm32f407vgtx"),
    0x419: ("STM32F42x/43x", "F4", 0x1FFF7A22, "stm32f429xi"),
    0x423: ("STM32F401xB/C (Black Pill)", "F4", 0x1FFF7A22, "stm32f401ccux"),
    0x433: ("STM32F401xD/E", "F4", 0x1FFF7A22, "stm32f401retx"),
    0x431: ("STM32F411 (Black Pill)", "F4", 0x1FFF7A22, "stm32f411ceux"),
    0x458: ("STM32F410", "F4", 0x1FFF7A22, "stm32f410rbtx"),
    0x441: ("STM32F412", "F4", 0x1FFF7A22, "stm32f412xg"),
    0x421: ("STM32F446", "F4", 0x1FFF7A22, "stm32f446retx"),
    0x434: ("STM32F469/479", "F4", 0x1FFF7A22, "stm32f469nihx"),
    0x463: ("STM32F413/423", "F4", 0x1FFF7A22, "stm32f413zhtx"),
    0x449: ("STM32F74x/75x", "F7", 0x1FF0F442, "stm32f746zgtx"),
    0x451: ("STM32F76x/77x", "F7", 0x1FF0F442, "stm32f767zi"),
    0x452: ("STM32F72x/73x", "F7", 0x1FF07A22, "stm32f722zetx"),
    0x450: ("STM32H74x/75x", "H7", 0x1FF1E880, "stm32h743xx"),
    0x483: ("STM32H72x/73x", "H7", 0x1FF1E880, "stm32h723xx"),
    0x480: ("STM32H7A3/7B3", "H7", 0x08FFF80C, "stm32h7b0xx"),
    0x457: ("STM32L01x/02x", "L0", 0x1FF8007C, "stm32l011k4tx"),
    0x425: ("STM32L03x/04x", "L0", 0x1FF8007C, "stm32l031x6"),
    0x417: ("STM32L05x/06x", "L0", 0x1FF8007C, "stm32l053r8tx"),
    0x447: ("STM32L07x/08x", "L0", 0x1FF8007C, "stm32l073rztx"),
    0x416: ("STM32L1 cat.1", "L1", 0x1FF8004C, "stm32l152rbtx"),
    0x429: ("STM32L1 cat.2", "L1", 0x1FF8004C, "stm32l152rbtx"),
    0x427: ("STM32L1 cat.3", "L1", 0x1FF800CC, "stm32l152rctx"),
    0x436: ("STM32L1 cat.4", "L1", 0x1FF800CC, "stm32l152retx"),
    0x437: ("STM32L1 cat.5/6", "L1", 0x1FF800CC, "stm32l152retx"),
    0x435: ("STM32L43x/44x", "L4", 0x1FFF75E0, "stm32l432kc"),
    0x462: ("STM32L45x/46x", "L4", 0x1FFF75E0, "stm32l452retx"),
    0x464: ("STM32L41x/42x", "L4", 0x1FFF75E0, "stm32l412kbtx"),
    0x415: ("STM32L47x/48x", "L4", 0x1FFF75E0, "stm32l475xg"),
    0x461: ("STM32L496/4A6", "L4", 0x1FFF75E0, "stm32l496zgtx"),
    0x470: ("STM32L4R/L4S", "L4", 0x1FFF75E0, "stm32l4r5zitx"),
    0x472: ("STM32L55x/56x", "L5", 0x0BFA05E0, "stm32l552zetxq"),
    0x466: ("STM32G03x/04x", "G0", 0x1FFF75E0, "stm32g031k8tx"),
    0x460: ("STM32G07x/08x", "G0", 0x1FFF75E0, "stm32g071rbtx"),
    0x467: ("STM32G0B1/C1", "G0", 0x1FFF75E0, "stm32g0b1retx"),
    0x456: ("STM32G05x/06x", "G0", 0x1FFF75E0, "stm32g051k8tx"),
    0x468: ("STM32G431/441", "G4", 0x1FFF75E0, "stm32g431kbtx"),
    0x469: ("STM32G47x/48x", "G4", 0x1FFF75E0, "stm32g474retx"),
    0x479: ("STM32G491/4A1", "G4", 0x1FFF75E0, "stm32g491retx"),
    0x443: ("STM32C011", "C0", 0x1FFF75A0, "stm32c011f6px"),
    0x453: ("STM32C031", "C0", 0x1FFF75A0, "stm32c031c6tx"),
    0x495: ("STM32WB55/35", "WB", 0x1FFF75E0, "stm32wb55rgvx"),
    0x497: ("STM32WLE5/E4", "WL", 0x1FFF75E0, "stm32wle5jcix"),
    0x482: ("STM32U575/585", "U5", 0x0BFA07A0, "stm32u575zitxq"),
    0x484: ("STM32H56x/57x", "H5", 0x08FFF80C, "stm32h563zitx"),
}
# where DBGMCU_IDCODE lives, by family group
IDCODE_ADDRS = [0xE0042000, 0x40015800, 0x5C001000, 0xE0044000]
RDP_HINT = ("Flash could not be read. The chip is probably read-protected (RDP level 1). "
            "Removing protection is possible but ERASES the whole chip.")


def human(n):
    if n is None:
        return "-"
    return f"{n} B" if n < 1024 else (f"{n / 1024:.1f} KB" if n < 1048576 else f"{n / 1048576:.2f} MB")


def used_size(flash: bytes) -> int:
    """Bytes actually holding data: everything up to the last non-0xFF byte."""
    stripped = flash.rstrip(b"\xff")
    return len(stripped)


def bin_to_ihex(data: bytes, base: int = FLASH_BASE) -> str:
    """Intel HEX so the dump can be re-flashed with any tool (Cube, Arduino, ...)."""
    lines = []

    def rec(typ, addr, payload):
        body = bytes([len(payload), (addr >> 8) & 0xFF, addr & 0xFF, typ]) + payload
        return ":" + (body + bytes([(-sum(body)) & 0xFF])).hex().upper()

    upper = None
    for i in range(0, len(data), 16):
        addr = base + i
        if addr >> 16 != upper:
            upper = addr >> 16
            lines.append(rec(4, 0, struct.pack(">H", upper)))
        lines.append(rec(0, addr & 0xFFFF, data[i:i + 16]))
    lines.append(rec(5, 0, struct.pack(">I", base | 1)))  # start address (thumb bit)
    lines.append(":00000001FF")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# ST-Link via pyOCD
# ---------------------------------------------------------------------------
def list_probes() -> list[tuple[str, str]]:
    from pyocd.core.helpers import ConnectHelper
    probes = ConnectHelper.get_all_connected_probes(blocking=False, print_wait_message=False)
    return [(p.unique_id, p.description) for p in probes]


def _session(target: str = "cortex_m", connect_mode: str = "attach", frequency: int = 1_800_000):
    from pyocd.core.helpers import ConnectHelper
    session = ConnectHelper.session_with_chosen_probe(
        blocking=False, return_first=True, target_override=target,
        options={"connect_mode": connect_mode, "frequency": frequency,
                 "resume_on_disconnect": True, "auto_unlock": False})
    if session is None:
        raise RuntimeError("No ST-Link / debug probe found. Plug it in (and install the ST-Link "
                           "driver if Windows shows it as an unknown device).")
    return session


def stlink_identify(target) -> dict:
    for addr in IDCODE_ADDRS:
        try:
            idcode = target.read32(addr)
        except Exception:
            continue
        dev = idcode & 0xFFF
        if dev in DEVICES:
            name, fam, fsize_reg, pyocd_target = DEVICES[dev]
            try:
                kb = target.read16(fsize_reg)
                flash = kb * 1024 if 0 < kb < 0xFFFF else None
            except Exception:
                flash = None
            return {"dev_id": dev, "rev": idcode >> 16, "name": name, "family": fam,
                    "flash_size": flash, "pyocd_target": pyocd_target}
    return {"dev_id": None, "name": "Unknown Cortex-M", "family": "?", "flash_size": None,
            "pyocd_target": None}


def stlink_info(connect_mode="attach", deep=True, progress=None, log=print) -> dict:
    with _session(connect_mode=connect_mode) as session:
        t = session.target
        info = stlink_identify(t)
        info["probe"] = session.probe.description
        info["core"] = getattr(t.selected_core, "name", "Cortex-M") if hasattr(t, "selected_core") else "Cortex-M"
        if deep and info["flash_size"]:
            try:
                flash = read_target_flash(t, info["flash_size"], progress)
                info["used"] = used_size(flash)
                info["flash_bytes"] = flash
            except Exception as exc:
                info["used"] = None
                info["error"] = f"{exc}. {RDP_HINT}"
        return info


def read_target_flash(target, size: int, progress=None) -> bytes:
    chunk = 16 * 1024
    out = bytearray()
    for off in range(0, size, chunk):
        out += bytes(target.read_memory_block8(FLASH_BASE + off, min(chunk, size - off)))
        if progress:
            progress(len(out), size)
    return bytes(out)


def stlink_dump(size: int | None = None, connect_mode="attach", progress=None) -> tuple[bytes, dict]:
    with _session(connect_mode=connect_mode) as session:
        info = stlink_identify(session.target)
        size = size or info["flash_size"] or 64 * 1024
        return read_target_flash(session.target, size, progress), info


def pyocd_has_target(name: str) -> bool:
    from pyocd.target import TARGET
    if name in TARGET:
        return True
    try:
        from pyocd.target.pack.pack_target import ManagedPacks
        return any(dev.part_number.lower() == name.lower() for dev in ManagedPacks.get_installed_targets())
    except Exception:
        return False


def pyocd_install_pack(name: str):
    from pyocd.__main__ import PyOCDTool
    try:
        code = PyOCDTool().run(["pack", "install", name])
    except SystemExit as e:
        code = e.code
    if code:
        raise RuntimeError(f"pyocd pack install {name} failed (needs internet).")


# ---------------------------------------------------------------------------
# Direct flash programming over SWD (no CMSIS pack needed)
#   F2/F4/F7      : sector flash, 32-bit programming, FLASH @ 0x40023C00
#   G0/G4/L4/WB/WL: page flash, 64-bit programming, FLASH @ 0x40022000 / 0x58004000
# ---------------------------------------------------------------------------
DIRECT_FAMILIES = {"F2", "F4", "F7", "G0", "G4", "L4", "WB", "WL"}
KEY1, KEY2 = 0x45670123, 0xCDEF89AB


def load_firmware(path: str, base: int = FLASH_BASE) -> list[tuple[int, bytes]]:
    """.bin/.hex/.elf -> [(address, data)] restricted to the flash address range."""
    low = path.lower()
    segs = []
    if low.endswith(".hex"):
        from intelhex import IntelHex
        ih = IntelHex(path)
        segs = [(a, ih.tobinstr(start=a, end=b - 1)) for a, b in ih.segments()]
    elif low.endswith(".elf"):
        from elftools.elf.elffile import ELFFile
        with open(path, "rb") as f:
            elf = ELFFile(f)
            for seg in elf.iter_segments():
                if seg["p_type"] == "PT_LOAD" and seg["p_filesz"] > 0:
                    segs.append((seg["p_paddr"], seg.data()[:seg["p_filesz"]]))
    else:
        with open(path, "rb") as f:
            segs = [(base, f.read())]
    segs = [(a, d) for a, d in segs if 0x08000000 <= a < 0x0A000000 and d]
    if not segs:
        raise RuntimeError("Nothing to program in flash (0x08000000...) found in that file.")
    segs.sort()
    merged = [list(segs[0])]
    for a, d in segs[1:]:
        pa, pd = merged[-1]
        if a <= pa + len(pd):
            merged[-1][1] = pd[:a - pa] + d + pd[a - pa + len(d):]
        elif a - (pa + len(pd)) < 64:          # small gap: fill with 0xFF
            merged[-1][1] = pd + b"\xff" * (a - pa - len(pd)) + d
        else:
            merged.append([a, d])
    return [(a, bytes(d)) for a, d in merged]


class DirectFlash:
    def __init__(self, target, info: dict, log=print):
        self.t, self.info, self.log = target, info, log
        fam = info["family"]
        self.kind = "F4" if fam in ("F2", "F4", "F7") else "G"
        base = 0x40023C00 if self.kind == "F4" else (0x58004000 if fam in ("WB", "WL") else 0x40022000)
        if self.kind == "F4":
            self.KEYR, self.SR, self.CR = base + 0x04, base + 0x0C, base + 0x10
            self.BUSY, self.ERR = 1 << 16, 0xF2          # PGSERR PGPERR PGAERR WRPERR OPERR
        else:
            self.KEYR, self.SR, self.CR = base + 0x08, base + 0x10, base + 0x14
            self.BUSY, self.ERR = (1 << 16) | (1 << 18), 0xC3FA

    # -- low level
    def _wait(self, timeout=5.0):
        t0 = time.time()
        while True:
            sr = self.t.read32(self.SR)
            if not sr & self.BUSY:
                break
            if time.time() - t0 > timeout:
                raise RuntimeError("Flash stayed busy - timeout")
        if sr & self.ERR:
            self.t.write32(self.SR, sr & self.ERR)
            raise RuntimeError(f"Flash error, SR=0x{sr:08x} (write protected or read-out protected chip?)")
        return sr

    def _prepare(self):
        self.t.halt()
        # freeze the watchdogs while the core is halted, or IWDG resets us mid-erase
        try:
            if self.info["family"] == "G0":
                self.t.write32(0x40015808, self.t.read32(0x40015808) | (1 << 12) | (1 << 11))
            else:
                self.t.write32(0xE0042008, self.t.read32(0xE0042008) | (1 << 12) | (1 << 11))
        except Exception:
            pass
        self._wait()
        self.t.write32(self.SR, self.ERR | 1)
        if self.t.read32(self.CR) & (1 << 31):
            self.t.write32(self.KEYR, KEY1)
            self.t.write32(self.KEYR, KEY2)
        if self.t.read32(self.CR) & (1 << 31):
            raise RuntimeError("Could not unlock flash (chip locked until next reset?)")

    def _lock(self):
        self.t.write32(self.CR, 1 << 31)

    # -- operations
    def mass_erase(self, bank2=False):
        if self.kind == "F4":
            mer = (1 << 2) | (2 << 8)                     # MER, PSIZE x32
            if self.info.get("dev_id") in (0x419, 0x434, 0x451):
                mer |= 1 << 15                            # MER1: second bank
        else:
            mer = (1 << 15) if bank2 else (1 << 2)        # MER2 / MER1
        self.t.write32(self.CR, mer)
        self.t.write32(self.CR, mer | (1 << 16))         # STRT
        self._wait(timeout=90)
        self.t.write32(self.CR, 0)

    def _is_blank(self, segs) -> bool:
        for a, d in segs:
            n = min(len(d), 4096)
            if bytes(self.t.read_memory_block8(a, n)) != b"\xff" * n:
                return False
        return True

    def erase(self):
        self._prepare()
        self.log("Mass erase (this can take up to ~30 s on big chips)...")
        self.mass_erase()
        if self.kind == "G" and not self._is_blank([(FLASH_BASE, b"\0" * 4096)]):
            self.mass_erase(bank2=True)
        self._lock()

    def program(self, segs, progress=None):
        total = sum(len(d) for _, d in segs)
        self._prepare()
        self.log("Mass erase...")
        self.mass_erase()
        if self.kind == "G" and not self._is_blank(segs):
            self.mass_erase(bank2=True)
            if not self._is_blank(segs):
                raise RuntimeError("Flash not blank after erase")
        done = 0
        self.log(f"Programming {human(total)}...")
        for addr, data in segs:
            align = 4 if self.kind == "F4" else 8
            pad = (-len(data)) % align
            data = data + b"\xff" * pad
            if self.kind == "F4":
                self.t.write32(self.CR, 1 | (2 << 8))     # PG, PSIZE x32
                step = 1024
                for off in range(0, len(data), step):
                    chunk = data[off:off + step]
                    words = list(struct.unpack(f"<{len(chunk) // 4}I", chunk))
                    self.t.write_memory_block32(addr + off, words)
                    self._wait()
                    done += len(chunk)
                    if progress:
                        progress(min(done, total), total)
            else:
                self.t.write32(self.CR, 1)               # PG
                for off in range(0, len(data), 8):
                    w0, w1 = struct.unpack_from("<II", data, off)
                    if w0 == w1 == 0xFFFFFFFF:
                        continue                          # already erased
                    self.t.write_memory_block32(addr + off, [w0, w1])
                    self._wait()
                    done_now = done + off
                    if progress and off % 2048 == 0:
                        progress(min(done_now, total), total)
                done += len(data)
            self.t.write32(self.CR, 0)
        self._lock()
        # verify after a reset so no flash cache can hide a bad write
        self.t.reset_and_halt()
        self.log("Verifying...")
        for addr, data in segs:
            back = bytes(self.t.read_memory_block8(addr, len(data)))
            if back != data:
                bad = next(i for i in range(len(data)) if back[i] != data[i])
                raise RuntimeError(f"Verify failed at 0x{addr + bad:08x}")
        if progress:
            progress(total, total)


def stlink_flash(path: str, target_name: str = "auto", address: int = FLASH_BASE,
                 connect_mode: str = "halt", progress=None, log=print):
    """Flash via ST-Link. Uses the direct driver for F2/F4/F7/G0/G4/L4/WB/WL,
    pyOCD's own flash algorithms for the rest (F0/F1/F3 are built in)."""
    user_target = (target_name or "auto").strip()
    with _session(connect_mode=connect_mode, frequency=4_000_000) as session:
        info = stlink_identify(session.target)
        log(f"Chip: {info['name']}, flash {human(info.get('flash_size'))}")
        if info["family"] in DIRECT_FAMILIES and (user_target == "auto" or not pyocd_has_target(user_target)):
            segs = load_firmware(path, address)
            DirectFlash(session.target, info, log).program(segs, progress)
            session.target.reset()
            log("Done - verified, chip reset and running.")
            return
    target = info.get("pyocd_target") if user_target == "auto" else user_target
    if not target:
        raise RuntimeError("Unknown chip. Type its pyOCD target name in 'pyOCD target', "
                           "or use the STM32CubeProgrammer option.")
    if not pyocd_has_target(target):
        log(f"'{target}' needs a CMSIS support pack - downloading it once (internet needed)...")
        pyocd_install_pack(target)
    from pyocd.flash.file_programmer import FileProgrammer
    with _session(target=target, connect_mode=connect_mode, frequency=4_000_000) as session:
        prog = FileProgrammer(session, progress=(lambda f: progress(f, 1)) if progress else None,
                              chip_erase="chip", smart_flash=False)
        kw = {"base_address": address} if path.lower().endswith(".bin") else {}
        prog.program(path, **kw)
        session.target.reset()
    log("Done - chip reset and running.")


def stlink_erase(target_name: str = "auto", connect_mode: str = "halt", log=print):
    with _session(connect_mode=connect_mode) as session:
        info = stlink_identify(session.target)
        if info["family"] in DIRECT_FAMILIES:
            DirectFlash(session.target, info, log).erase()
            session.target.reset()
            return
    target = info.get("pyocd_target") if target_name in ("", "auto") else target_name
    if not target:
        raise RuntimeError("Unknown chip - set 'pyOCD target'.")
    if not pyocd_has_target(target):
        pyocd_install_pack(target)
    from pyocd.flash.eraser import FlashEraser
    with _session(target=target, connect_mode=connect_mode) as session:
        FlashEraser(session, FlashEraser.Mode.CHIP).erase()
        session.target.reset()


def stlink_reset():
    with _session() as session:
        session.target.reset()


# ---------------------------------------------------------------------------
# UART ROM bootloader via stm32loader (BOOT0 high, TX->PA10, RX->PA9)
# ---------------------------------------------------------------------------
def uart_run(args: list[str]):
    from stm32loader.main import main
    main(*args, avoid_system_exit=True)


def uart_info(port, family, baud=115200):
    args = ["-p", port, "-b", str(baud)]
    if family:
        args += ["-f", family]
    uart_run(args)


def uart_read(port, family, size, out_path, baud=115200):
    args = ["-p", port, "-b", str(baud), "-r", "-l", str(size)]
    if family:
        args += ["-f", family]
    uart_run(args + [out_path])


def uart_write(port, family, path, baud=115200, address=FLASH_BASE):
    args = ["-p", port, "-b", str(baud), "-e", "-w", "-v", "-a", hex(address)]
    if family:
        args += ["-f", family]
    uart_run(args + [path])


# ---------------------------------------------------------------------------
# External CLI tools (only if the user has them)
# ---------------------------------------------------------------------------
def find_cube() -> str | None:
    from .paths import portable_tools_dir
    local = portable_tools_dir()
    cands = [shutil.which("STM32_Programmer_CLI", path=local) if local else None,
             shutil.which("STM32_Programmer_CLI")]
    if local:
        cands += glob.glob(os.path.join(local, "**", "STM32_Programmer_CLI.exe"), recursive=True)
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
        cands += glob.glob(os.path.join(base, "STMicroelectronics", "**", "STM32_Programmer_CLI.exe"),
                           recursive=True)
    return next((c for c in cands if c and os.path.isfile(c)), None)


def find_dfu_util() -> str | None:
    from .esp_board import find_tool
    return find_tool("dfu-util")


def run_cli(cmd: list[str], log=print) -> int:
    log("$ " + " ".join(f'"{c}"' if " " in c else c for c in cmd))
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for line in p.stdout:
        log(line.rstrip("\n"))
    code = p.wait()
    if code:
        raise RuntimeError(f"{os.path.basename(cmd[0])} exited with code {code}")
    return code


def cube_port_arg(conn: str, serial_port: str) -> list[str]:
    return {"cube-swd": ["port=SWD", "mode=UR"], "cube-uart": [f"port={serial_port}"],
            "cube-usb": ["port=USB1"]}[conn]


def cube_info(cube, conn, serial_port, log):
    run_cli([cube, "-c", *cube_port_arg(conn, serial_port)], log)


def cube_read(cube, conn, serial_port, size, out_path, log):
    run_cli([cube, "-c", *cube_port_arg(conn, serial_port), "-u", hex(FLASH_BASE), hex(size), out_path], log)


def cube_write(cube, conn, serial_port, path, log, address=FLASH_BASE):
    args = [cube, "-c", *cube_port_arg(conn, serial_port), "-e", "all", "-w", path]
    if path.lower().endswith(".bin"):
        args.append(hex(address))
    run_cli(args + ["-v", "-rst"], log)


def dfu_read(dfu, size, out_path, log):
    if os.path.exists(out_path):
        os.remove(out_path)  # dfu-util refuses to overwrite
    run_cli([dfu, "-a", "0", "-s", f"{hex(FLASH_BASE)}:{size}", "-U", out_path], log)


def dfu_write(dfu, path, log, address=FLASH_BASE):
    run_cli([dfu, "-a", "0", "-s", f"{hex(address)}:leave", "-D", path], log)


def dfu_list(dfu, log):
    run_cli([dfu, "-l"], log)
