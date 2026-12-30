"""Offline parsers for ESP32 flash contents.

Everything in here works on bytes / a read(offset, length) callable, so it is
used both on a live board and on a flash dump (.bin) on disk.
"""
from __future__ import annotations

import json
import os
import re
import struct
from dataclasses import dataclass, field

# --------------------------------------------------------------------------
# Partition table
# --------------------------------------------------------------------------
PARTITION_TABLE_OFFSET = 0x8000
PARTITION_TABLE_SIZE = 0xC00

TYPE_NAMES = {0x00: "app", 0x01: "data", 0x02: "bootloader", 0x03: "part_table"}
APP_SUBTYPES = {0x00: "factory", 0x20: "test", **{0x10 + i: f"ota_{i}" for i in range(16)}}
DATA_SUBTYPES = {
    0x00: "ota", 0x01: "phy", 0x02: "nvs", 0x03: "coredump", 0x04: "nvs_keys",
    0x05: "efuse", 0x06: "undefined", 0x80: "esphttpd", 0x81: "fat",
    0x82: "spiffs", 0x83: "littlefs",
}


@dataclass
class Partition:
    label: str
    type: int
    subtype: int
    offset: int
    size: int
    flags: int = 0
    # filled in by analysis
    used: int | None = None
    note: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def type_name(self) -> str:
        return TYPE_NAMES.get(self.type, f"0x{self.type:02x}")

    @property
    def subtype_name(self) -> str:
        if self.type == 0:
            return APP_SUBTYPES.get(self.subtype, f"0x{self.subtype:02x}")
        if self.type == 1:
            return DATA_SUBTYPES.get(self.subtype, f"0x{self.subtype:02x}")
        return f"0x{self.subtype:02x}"

    @property
    def is_app(self) -> bool:
        return self.type == 0

    @property
    def fs_kind(self) -> str | None:
        """'littlefs' / 'spiffs' / 'fat' / None. Arduino often labels a
        LittleFS partition with subtype spiffs, so the label is a hint too."""
        if self.type != 1:
            return None
        if self.subtype == 0x83:
            return "littlefs"
        if self.subtype == 0x82:
            return "spiffs"  # may really be LittleFS - detected from content
        if self.subtype == 0x81:
            return "fat"
        return None


def parse_partition_table(data: bytes) -> list[Partition]:
    parts = []
    for i in range(0, len(data) - 31, 32):
        entry = data[i:i + 32]
        magic = entry[:2]
        if magic == b"\xaa\x50":
            typ, sub, off, size = struct.unpack_from("<BBII", entry, 2)
            label = entry[12:28].split(b"\x00")[0].decode("ascii", "replace")
            flags = struct.unpack_from("<I", entry, 28)[0]
            parts.append(Partition(label, typ, sub, off, size, flags))
        elif magic == b"\xeb\xeb" or entry == b"\xff" * 32:
            break  # MD5 entry or end of table
        else:
            break
    return parts


# --------------------------------------------------------------------------
# Firmware (app / bootloader) image
# --------------------------------------------------------------------------
IMAGE_CHIP_IDS = {
    0: "ESP32", 2: "ESP32-S2", 5: "ESP32-C3", 9: "ESP32-S3", 12: "ESP32-C2",
    13: "ESP32-C6", 16: "ESP32-H2", 18: "ESP32-P4", 20: "ESP32-C61",
    23: "ESP32-C5", 25: "ESP32-H21", 28: "ESP32-H4",
}
FLASH_SIZES = {0: "1MB", 1: "2MB", 2: "4MB", 3: "8MB", 4: "16MB", 5: "32MB", 6: "64MB", 7: "128MB"}
FLASH_MODES = {0: "QIO", 1: "QOUT", 2: "DIO", 3: "DOUT"}
APP_DESC_MAGIC = 0xABCD5432


def _cstr(b: bytes) -> str:
    return b.split(b"\x00")[0].decode("utf-8", "replace")


def parse_image(read, limit: int | None = None) -> dict | None:
    """Parse an ESP image (app or bootloader). `read(off, n)` reads relative
    to the start of the image. Returns None when there is no valid image."""
    hdr = read(0, 24)
    if len(hdr) < 24 or hdr[0] != 0xE9:
        return None
    seg_count = hdr[1]
    if not 0 < seg_count <= 16:
        return None
    info = {
        "segments": seg_count,
        "flash_mode": FLASH_MODES.get(hdr[2], str(hdr[2])),
        "flash_size": FLASH_SIZES.get(hdr[3] >> 4, "?"),
        "entry": struct.unpack_from("<I", hdr, 4)[0],
        "chip": IMAGE_CHIP_IDS.get(struct.unpack_from("<H", hdr, 12)[0], "unknown"),
        "hash_appended": hdr[23] == 1,
    }
    pos = 24
    for i in range(seg_count):
        sh = read(pos, 8)
        if len(sh) < 8:
            return None
        load_addr, length = struct.unpack("<II", sh)
        if limit is not None and pos + 8 + length > limit:
            return None
        if i == 0:
            desc = read(pos + 8, 256)
            if len(desc) >= 176 and struct.unpack_from("<I", desc, 0)[0] == APP_DESC_MAGIC:
                info.update({
                    "secure_version": struct.unpack_from("<I", desc, 4)[0],
                    "version": _cstr(desc[16:48]),
                    "project_name": _cstr(desc[48:80]),
                    "build_time": _cstr(desc[80:96]),
                    "build_date": _cstr(desc[96:112]),
                    "idf_version": _cstr(desc[112:144]),
                    "elf_sha256": desc[144:176].hex(),
                })
        pos += 8 + length
    pos += 15 - (pos % 16)  # pad so the checksum byte ends on a 16-byte boundary
    pos += 1  # checksum
    if info["hash_appended"]:
        pos += 32
    info["size"] = pos
    return info


# --------------------------------------------------------------------------
# OTA data -> which app partition boots
# --------------------------------------------------------------------------
OTA_STATES = {0: "new", 1: "pending verify", 2: "valid", 3: "invalid", 4: "aborted",
              0xFFFFFFFF: "undefined"}


def active_app(parts: list[Partition], otadata: bytes | None) -> str | None:
    apps = [p for p in parts if p.is_app]
    otas = sorted([p for p in apps if 0x10 <= p.subtype < 0x20], key=lambda p: p.subtype)
    factory = next((p for p in apps if p.subtype == 0), None)
    best = None
    if otadata and otas:
        for sector in (0, 0x1000):
            if len(otadata) < sector + 32:
                continue
            seq = struct.unpack_from("<I", otadata, sector)[0]
            state = struct.unpack_from("<I", otadata, sector + 24)[0]
            if seq in (0, 0xFFFFFFFF) or state in (3, 4):
                continue
            if best is None or seq > best:
                best = seq
    if best is not None:
        return otas[(best - 1) % len(otas)].label
    if factory:
        return factory.label
    return otas[0].label if otas else None


# --------------------------------------------------------------------------
# NVS (Preferences library, WiFi credentials, calibration ...)
# --------------------------------------------------------------------------
NVS_TYPES = {0x01: "u8", 0x02: "u16", 0x04: "u32", 0x08: "u64", 0x11: "i8", 0x12: "i16",
             0x14: "i32", 0x18: "i64", 0x21: "string", 0x41: "blob", 0x42: "blob_data",
             0x48: "blob_index"}
_INT_FMT = {0x01: "<B", 0x02: "<H", 0x04: "<I", 0x08: "<Q", 0x11: "<b", 0x12: "<h",
            0x14: "<i", 0x18: "<q"}
NVS_PAGE = 4096
_PAGE_OK = {0xFFFFFFFE: "active", 0xFFFFFFFC: "full", 0xFFFFFFF8: "freeing"}


def parse_nvs(data: bytes) -> dict:
    """Return {"entries": [...], "used_entries": n, "total_entries": n}."""
    pages = []
    for off in range(0, len(data) - NVS_PAGE + 1, NVS_PAGE):
        state, seq = struct.unpack_from("<II", data, off)
        if state in _PAGE_OK:
            pages.append((seq, off))
    pages.sort()
    namespaces = {0: ""}
    values: dict[tuple, dict] = {}
    blob_chunks: dict[tuple, dict[int, bytes]] = {}
    blob_index: dict[tuple, tuple] = {}
    used = 0

    for _, off in pages:
        bitmap = data[off + 32: off + 64]
        states = [(bitmap[i // 4] >> ((i % 4) * 2)) & 3 for i in range(126)]
        used += sum(1 for s in states if s != 3)
        i = 0
        while i < 126:
            if states[i] != 2:
                i += 1
                continue
            e = off + 64 + i * 32
            ns, typ, span, chunk = data[e], data[e + 1], data[e + 2], data[e + 3]
            key = _cstr(data[e + 8:e + 24])
            payload = data[e + 24:e + 32]
            if span < 1 or i + span > 126:
                span = 1
            if ns == 0 and typ == 0x01:
                namespaces[payload[0]] = key
            elif typ in _INT_FMT:
                fmt = _INT_FMT[typ]
                val = struct.unpack_from(fmt, payload)[0]
                values[(ns, key)] = {"type": NVS_TYPES[typ], "value": val}
            elif typ in (0x21, 0x41, 0x42):
                size = struct.unpack_from("<H", payload)[0]
                raw = data[e + 32: e + 32 + min(size, (span - 1) * 32)]
                if typ == 0x21:
                    values[(ns, key)] = {"type": "string", "value": raw.rstrip(b"\x00").decode("utf-8", "replace")}
                elif typ == 0x41:
                    values[(ns, key)] = {"type": "blob", "value": raw}
                else:
                    blob_chunks.setdefault((ns, key), {})[chunk] = raw
            elif typ == 0x48:
                size, count, start = struct.unpack_from("<IBB", payload)
                blob_index[(ns, key)] = (size, count, start)
            i += span

    for k, (size, count, start) in blob_index.items():
        chunks = blob_chunks.get(k, {})
        raw = b"".join(chunks.get(start + n, b"") for n in range(count))[:size]
        values[k] = {"type": "blob", "value": raw}

    entries = []
    for (ns, key), v in values.items():
        entries.append({"namespace": namespaces.get(ns, f"ns{ns}"), "key": key, **v})
    entries.sort(key=lambda x: (x["namespace"], x["key"]))
    total = (len(data) // NVS_PAGE) * 126
    return {"entries": entries, "used_entries": used, "total_entries": total}


def nvs_highlights(entries: list[dict]) -> list[str]:
    """Human-friendly extras, e.g. the WiFi network the board remembers."""
    out = []
    lookup = {(e["namespace"], e["key"]): e["value"] for e in entries}
    ssid = lookup.get(("nvs.net80211", "sta.ssid"))
    if isinstance(ssid, (bytes, bytearray)) and len(ssid) >= 4:
        n = struct.unpack_from("<I", ssid)[0]
        name = ssid[4:4 + min(n, 32)].decode("utf-8", "replace")
        if name:
            out.append(f"Saved WiFi SSID: {name}")
            pw = lookup.get(("nvs.net80211", "sta.pswd"))
            if isinstance(pw, (bytes, bytearray)):
                out.append(f"Saved WiFi password: {_cstr(bytes(pw))}")
    return out


def nvs_to_json(entries: list[dict]) -> str:
    def conv(v):
        if isinstance(v, (bytes, bytearray)):
            try:
                txt = bytes(v).decode("utf-8")
                if txt.isprintable():
                    return {"hex": bytes(v).hex(), "text": txt}
            except UnicodeDecodeError:
                pass
            return {"hex": bytes(v).hex()}
        return v
    return json.dumps([{**e, "value": conv(e["value"])} for e in entries], indent=2)


# --------------------------------------------------------------------------
# Filesystems
# --------------------------------------------------------------------------
def detect_fs(data: bytes) -> str | None:
    head = data[:8192]
    if b"littlefs" in head:
        return "littlefs"
    if data[:4096].count(b"\xff") == 4096 and data[4096:8192].count(b"\xff") == 4096:
        return "empty"
    if head[:3] in (b"\xeb\x3c\x90", b"\xeb\xfe\x90") or b"FAT" in head[:100]:
        return "fat"
    # SPIFFS: first lookup page holds 16-bit object ids, many 0xffff
    return "spiffs"


def littlefs_open(data: bytes, block_size: int = 4096):
    from littlefs import LittleFS
    fs = LittleFS(block_size=block_size, block_count=len(data) // block_size, mount=False)
    fs.context.buffer = bytearray(data)
    fs.mount()
    return fs


def littlefs_open_lazy(read_fn, size: int, block_size: int = 4096):
    """Mount LittleFS straight off a live board: only the blocks LittleFS asks
    for are read, so listing a 12 MB filesystem takes seconds, not minutes."""
    from littlefs import LittleFS
    from littlefs.context import UserContext

    class LazyContext(UserContext):
        def __init__(self):
            self.cache: dict[int, bytes] = {}
            self.buffer = bytearray()
            self.in_size = size

        def read(self, cfg, block, off, n):
            if block not in self.cache:
                self.cache[block] = read_fn(block * block_size, block_size)
            return bytearray(self.cache[block][off:off + n])

        def prog(self, cfg, block, off, data):
            return -30  # read only (LFS_ERR_ROFS)

        def erase(self, cfg, block):
            return -30

        def sync(self, cfg):
            return 0

    fs = LittleFS(context=LazyContext(), block_size=block_size,
                  block_count=size // block_size, mount=False)
    fs.mount()
    return fs


def littlefs_list(data_or_fs, size: int | None = None) -> tuple[list[tuple[str, int]], int, int]:
    """-> ([(path, size)], used_bytes, total_bytes)"""
    if isinstance(data_or_fs, (bytes, bytearray)):
        fs, size = littlefs_open(data_or_fs), len(data_or_fs)
    else:
        fs = data_or_fs
    files = []
    for root, _dirs, names in fs.walk("/"):
        for n in names:
            p = (root.rstrip("/") + "/" + n)
            files.append((p, fs.stat(p).size))
    used = fs.used_block_count * 4096
    return files, used, size


def littlefs_extract(data: bytes, out_dir: str) -> list[str]:
    fs = littlefs_open(data)
    written = []
    for root, _dirs, names in fs.walk("/"):
        for n in names:
            p = root.rstrip("/") + "/" + n
            dest = os.path.join(out_dir, *p.strip("/").split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with fs.open(p, "rb") as src, open(dest, "wb") as dst:
                dst.write(src.read())
            written.append(p)
    return written


def littlefs_build(src_dir: str, size: int, block_size: int = 4096, name_max: int = 64) -> bytes:
    """Make a LittleFS image that the Arduino-ESP32 / esp_littlefs driver mounts."""
    from littlefs import LittleFS
    kwargs = dict(block_size=block_size, block_count=size // block_size, name_max=name_max,
                  read_size=128, prog_size=128, lookahead_size=128)
    try:  # disk format 2.0 mounts on both old and new esp_littlefs versions
        fs = LittleFS(disk_version=0x00020000, **kwargs)
    except TypeError:
        fs = LittleFS(**kwargs)
    for root, _dirs, names in os.walk(src_dir):
        rel = os.path.relpath(root, src_dir).replace("\\", "/")
        target = "/" if rel == "." else "/" + rel
        if target != "/":
            fs.makedirs(target, exist_ok=True)
        for n in names:
            with open(os.path.join(root, n), "rb") as f:
                content = f.read()
            with fs.open(target.rstrip("/") + "/" + n, "wb") as out:
                out.write(content)
    return bytes(fs.context.buffer)


def spiffs_files(data: bytes, page_size: int = 256, block_size: int = 4096) -> tuple[dict, int]:
    """Read files out of an ESP SPIFFS image (default ESP-IDF/Arduino config:
    256-byte pages, 4 KiB blocks, 16-bit ids). Returns ({name: bytes}, used_bytes)."""
    pages_per_block = block_size // page_size
    lu_pages = max(1, (pages_per_block * 2) // page_size)
    headers = {}   # obj_id -> (name, size, final)
    chunks: dict[int, dict[int, tuple[bytes, bool]]] = {}
    used_pages = 0
    for b in range(len(data) // block_size):
        base = b * block_size
        lu = data[base: base + lu_pages * page_size]
        for p in range(lu_pages, pages_per_block):
            lu_id = struct.unpack_from("<H", lu, (p - lu_pages) * 2)[0]
            if lu_id in (0xFFFF, 0x0000):
                continue
            off = base + p * page_size
            obj_id, span, flags = struct.unpack_from("<HHB", data, off)
            if flags & 0x01 or not flags & 0x80:   # unused or deleted
                continue
            used_pages += 1
            final = not flags & 0x02
            if obj_id & 0x8000:              # index page
                if span == 0 and flags & 0x40 and not flags & 0x04:
                    size = struct.unpack_from("<I", data, off + 8)[0]
                    name = _cstr(data[off + 13: off + 13 + 32])
                    oid = obj_id & 0x7FFF
                    if oid not in headers or final:
                        headers[oid] = (name, size, final)
            else:
                d = chunks.setdefault(obj_id, {})
                if span not in d or final:
                    d[span] = (data[off + 5: off + page_size], final)
    files = {}
    for oid, (name, size, _f) in headers.items():
        parts = chunks.get(oid, {})
        blob = b"".join(parts[s][0] for s in sorted(parts))
        if size != 0xFFFFFFFF:
            blob = blob[:size]
        if _plausible_name(name):
            files[name] = blob
    return files, used_pages * page_size


def _plausible_name(name: str) -> bool:
    """Reject names decoded from stale/corrupt pages (binary junk)."""
    return bool(name.strip()) and "�" not in name and name.isprintable()


_WIN_BAD = re.compile(r'[<>:"|?*\\\x00-\x1f]')
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                 *(f"LPT{i}" for i in range(1, 10))}


def _safe_parts(name: str) -> list[str]:
    """Split a device path into components that are legal on Windows and
    cannot escape the output directory."""
    out = []
    for p in name.split("/"):
        p = _WIN_BAD.sub("_", p).strip().rstrip(".")
        if not p or p in (".", ".."):
            continue
        if p.split(".")[0].upper() in _WIN_RESERVED:
            p = "_" + p
        out.append(p)
    return out or ["unnamed"]


def spiffs_extract(data: bytes, out_dir: str) -> list[str]:
    files, _ = spiffs_files(data)
    for name, blob in files.items():
        dest = os.path.join(out_dir, *_safe_parts(name))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(blob)
    return list(files)


# --------------------------------------------------------------------------
# Whole-flash analysis (used for both live boards and .bin dumps)
# --------------------------------------------------------------------------
def human(n: int | None) -> str:
    if n is None:
        return "-"
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1048576:.2f} MB"


def analyse_partition(p: Partition, read_part, deep: bool = True, log=print):
    """Fill p.used / p.note / p.extra. read_part(off, n) is relative to p.offset."""
    try:
        if p.is_app:
            info = parse_image(read_part, limit=p.size)
            if info:
                p.used = info["size"]
                p.extra["image"] = info
                name = info.get("project_name") or "app"
                p.note = f"{name} {info.get('version', '')} built {info.get('build_date', '')}".strip()
            else:
                p.used = 0
                p.note = "empty (no firmware)"
        elif p.type == 1 and p.subtype == 0x02 and deep:
            nvs = parse_nvs(read_part(0, p.size))
            p.used = int(p.size * nvs["used_entries"] / max(1, nvs["total_entries"]))
            p.extra["nvs"] = nvs["entries"]
            p.note = f"{len(nvs['entries'])} keys"
            hl = nvs_highlights(nvs["entries"])
            if hl:
                p.note += " | " + "; ".join(hl)
        elif p.fs_kind and deep:
            kind = detect_fs(read_part(0, 8192))
            p.extra["fs_kind"] = kind
            if kind == "littlefs":
                files, used, _ = littlefs_list(littlefs_open_lazy(read_part, p.size), p.size)
                p.used = used
                p.extra["files"] = files
                p.note = f"LittleFS, {len(files)} files"
            elif kind == "spiffs":
                files, used = spiffs_files(read_part(0, p.size))
                p.used = used
                p.extra["files"] = [(n, len(b)) for n, b in files.items()]
                p.note = f"SPIFFS, {len(files)} files"
            elif kind == "empty":
                p.used = 0
                p.note = "empty / never formatted"
            else:
                p.note = "FAT (wear-levelled) - raw dump only"
    except Exception as exc:  # a corrupt region must not stop the whole scan
        p.note = f"could not read: {exc}"
        log(f"[{p.label}] {exc}")


def extract_dump(flash: bytes, out_dir: str, log=print) -> list[Partition]:
    """Split a full flash dump into partitions and pull everything useful out."""
    os.makedirs(out_dir, exist_ok=True)
    parts = parse_partition_table(flash[PARTITION_TABLE_OFFSET:PARTITION_TABLE_OFFSET + PARTITION_TABLE_SIZE])
    if not parts:
        raise ValueError("No partition table at 0x8000 - is this a full ESP32 flash dump?")

    # bootloader lives at 0x0 (S3/C3/C6...) or 0x1000 (ESP32/S2)
    for boot_off in (0x0, 0x1000, 0x2000):
        if flash[boot_off:boot_off + 1] == b"\xe9":
            bl = parse_image(lambda o, n: flash[boot_off + o: boot_off + o + n])
            if bl:
                with open(os.path.join(out_dir, f"bootloader@0x{boot_off:x}.bin"), "wb") as f:
                    f.write(flash[boot_off: boot_off + bl["size"]])
                log(f"bootloader: {bl['chip']} image, {human(bl['size'])}")
                break
    with open(os.path.join(out_dir, "partition-table@0x8000.bin"), "wb") as f:
        f.write(flash[PARTITION_TABLE_OFFSET:PARTITION_TABLE_OFFSET + PARTITION_TABLE_SIZE])

    csv = ["# Name, Type, SubType, Offset, Size, Flags"]
    otadata = None
    for p in parts:
        csv.append(f"{p.label}, {p.type_name}, {p.subtype_name}, 0x{p.offset:x}, 0x{p.size:x},"
                   + (" encrypted" if p.flags & 1 else ""))
        if p.type == 1 and p.subtype == 0:
            otadata = flash[p.offset:p.offset + p.size]
    with open(os.path.join(out_dir, "partitions.csv"), "w") as f:
        f.write("\n".join(csv) + "\n")

    boot = active_app(parts, otadata)
    summary = []
    for p in parts:
        region = flash[p.offset:p.offset + p.size]
        if len(region) < p.size:
            log(f"[{p.label}] beyond end of dump, skipped")
            continue
        export_partition(p, region, out_dir, boot, log, raw_subdir="partitions")
        summary.append(f"{p.label:<12} {p.type_name:<5} {p.subtype_name:<9} 0x{p.offset:06x} "
                       f"{human(p.size):>9}  used {human(p.used):>9}  {p.note}")
    with open(os.path.join(out_dir, "README.txt"), "w", encoding="utf-8") as f:
        f.write("ESP32 flash dump extracted by BoardDesk\n\n")
        f.write(f"Boot partition: {boot}\n\n")
        f.write("\n".join(summary) + "\n\n")
        f.write("Note: firmware_*.bin are compiled machine code. They can be flashed back\n"
                "or to another board, but they cannot be turned back into your .ino/.cpp source.\n")
    return parts


def export_partition(p: Partition, region: bytes, out_dir: str, boot_label: str | None = None,
                     log=print, raw_subdir: str = "") -> None:
    """Save one partition: raw .bin always, plus firmware / files / NVS JSON
    depending on what it contains."""
    analyse_partition(p, lambda o, n: region[o:o + n], deep=True, log=log)
    raw_dir = os.path.join(out_dir, raw_subdir) if raw_subdir else out_dir
    os.makedirs(raw_dir, exist_ok=True)
    with open(os.path.join(raw_dir, f"{p.label}@0x{p.offset:x}.bin"), "wb") as f:
        f.write(region)
    if p.is_app and p.used:
        name = f"firmware_{p.label}.bin"
        with open(os.path.join(out_dir, name), "wb") as f:
            f.write(region[:p.used])
        tag = " (BOOTS THIS ONE)" if p.label == boot_label else ""
        log(f"[{p.label}] firmware {human(p.used)} -> {name}{tag}")
    if "nvs" in p.extra:
        name = f"nvs_{p.label}.json"
        with open(os.path.join(out_dir, name), "w", encoding="utf-8") as f:
            f.write(nvs_to_json(p.extra["nvs"]))
        log(f"[{p.label}] {len(p.extra['nvs'])} NVS keys -> {name}")
    kind = p.extra.get("fs_kind")
    if kind in ("littlefs", "spiffs"):
        dest = os.path.join(out_dir, f"files_{p.label}")
        names = littlefs_extract(region, dest) if kind == "littlefs" else spiffs_extract(region, dest)
        log(f"[{p.label}] {kind}: extracted {len(names)} files -> files_{p.label}/")
