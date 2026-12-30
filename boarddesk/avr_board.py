"""Classic Arduino (AVR) boards through avrdude."""
from __future__ import annotations

import os
import re

from .esp_board import find_tool
from .stm32_board import run_cli

# name -> (mcu, programmer, baud, flash bytes, bootloader bytes)
BOARDS = {
    "Arduino Uno / Nano (new bootloader)": ("m328p", "arduino", 115200, 32768, 512),
    "Arduino Nano (old bootloader)": ("m328p", "arduino", 57600, 32768, 2048),
    "Arduino Mega 2560": ("m2560", "wiring", 115200, 262144, 8192),
    "Arduino Pro Mini 3.3V/8MHz": ("m328p", "arduino", 57600, 32768, 2048),
}
SIGNATURES = {"1e950f": "ATmega328P", "1e9514": "ATmega328", "1e9801": "ATmega2560",
              "1e9587": "ATmega32U4", "1e9406": "ATmega168", "1e950b": "ATmega328PB"}


def find_avrdude(override: str | None = None) -> str | None:
    if override and os.path.isfile(override):
        return override
    extra = [r"C:\Program Files (x86)\Arduino\hardware\tools\avr\bin",
             os.path.join(os.path.expanduser("~"), "Downloads")]
    return find_tool("avrdude", extra)


def _base(avrdude, board, port):
    mcu, prog, baud, *_ = BOARDS[board]
    cmd = [avrdude]
    conf = os.path.join(os.path.dirname(avrdude), "avrdude.conf")
    if not os.path.exists(conf):
        conf = os.path.join(os.path.dirname(avrdude), "..", "etc", "avrdude.conf")
    if os.path.exists(conf):
        cmd += ["-C", os.path.normpath(conf)]
    if prog == "wiring":
        cmd += ["-D"]
    return cmd + ["-p", mcu, "-c", prog, "-P", port, "-b", str(baud)]


def info(avrdude, board, port, log) -> dict:
    lines = []
    run_cli(_base(avrdude, board, port), lambda l: (lines.append(l), log(l)))
    text = "\n".join(lines)
    m = re.search(r"signature\s*=\s*0x([0-9a-fA-F]{6})", text)
    sig = m.group(1).lower() if m else None
    return {"signature": sig, "mcu": SIGNATURES.get(sig, "unknown") if sig else "?"}


def read_flash(avrdude, board, port, out_hex, log) -> tuple[bytes, int]:
    """Returns (binary image, bytes used by the sketch)."""
    from intelhex import IntelHex
    run_cli(_base(avrdude, board, port) + ["-U", f"flash:r:{out_hex}:i"], log)
    ih = IntelHex(out_hex)
    _mcu, _p, _b, size, boot = BOARDS[board]
    data = ih.tobinstr(start=0, size=size)
    sketch = data[:size - boot].rstrip(b"\xff")
    return data, len(sketch)


def read_eeprom(avrdude, board, port, out_hex, log):
    run_cli(_base(avrdude, board, port) + ["-U", f"eeprom:r:{out_hex}:i"], log)


def write_flash(avrdude, board, port, path, log):
    fmt = "i" if path.lower().endswith(".hex") else "r"
    run_cli(_base(avrdude, board, port) + ["-U", f"flash:w:{path}:{fmt}"], log)
