"""Serial port discovery with a guess of what is on the other end."""
from __future__ import annotations

from dataclasses import dataclass

from serial.tools import list_ports

# (vid, pid or None) -> (description, family guess or None)
KNOWN = {
    (0x303A, 0x1001): ("ESP32-S3/C3/C6 native USB", "ESP32"),
    (0x303A, None): ("Espressif USB", "ESP32"),
    (0x10C4, None): ("CP210x USB-serial (usually ESP32)", "ESP32"),
    (0x1A86, 0x55D4): ("CH9102 USB-serial (usually ESP32)", "ESP32"),
    (0x1A86, 0x7523): ("CH340 USB-serial (ESP32 or Arduino clone)", None),
    (0x1A86, None): ("WCH USB-serial", None),
    (0x0403, None): ("FTDI USB-serial", None),
    (0x0483, 0x374B): ("ST-Link V2-1 virtual COM (Nucleo/Discovery)", "STM32"),
    (0x0483, 0x374E): ("ST-Link V3 virtual COM", "STM32"),
    (0x0483, 0x374F): ("ST-Link V3 virtual COM", "STM32"),
    (0x0483, 0x3752): ("ST-Link V2-1 virtual COM", "STM32"),
    (0x0483, 0x3753): ("ST-Link V3 virtual COM", "STM32"),
    (0x0483, 0x3754): ("ST-Link V3 virtual COM", "STM32"),
    (0x0483, 0x5740): ("STM32 USB CDC (running sketch)", "STM32"),
    (0x0483, None): ("STMicroelectronics device", "STM32"),
    (0x2341, None): ("Arduino", "Arduino AVR"),
    (0x2A03, None): ("Arduino", "Arduino AVR"),
    (0x2E8A, None): ("Raspberry Pi Pico / RP2040", None),
}


@dataclass
class PortInfo:
    device: str
    label: str
    family: str | None
    vid: int | None
    pid: int | None

    @property
    def display(self) -> str:
        return f"{self.device}  -  {self.label}"


def identify(vid, pid):
    if vid is None:
        return None
    return KNOWN.get((vid, pid)) or KNOWN.get((vid, None))


def scan() -> list[PortInfo]:
    out = []
    for p in sorted(list_ports.comports(), key=lambda p: _port_key(p.device)):
        known = identify(p.vid, p.pid)
        if known:
            label, fam = known
        elif "bluetooth" in (p.description or "").lower():
            label, fam = "Bluetooth serial", None
        else:
            label, fam = p.description or "Serial port", None
        if p.vid is not None:
            label += f"  [{p.vid:04X}:{p.pid:04X}]"
        out.append(PortInfo(p.device, label, fam, p.vid, p.pid))
    return out


def _port_key(dev: str):
    digits = "".join(c for c in dev if c.isdigit())
    return (dev.rstrip("0123456789"), int(digits) if digits else 0)
