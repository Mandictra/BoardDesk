# BoardDesk

One window for ESP32, STM32 and Arduino boards: serial monitor, plotter, uploading,
board info and flash usage, and backup/extraction of everything on the chip.
You don't need PlatformIO or the Arduino IDE open. It can pick up their builds by itself.

**Start:** double-click `BoardDesk.bat`. The first run installs the Python packages.

## Tabs

| Tab | What it does |
|---|---|
| **Serial monitor** | Colours ESP log levels, crashes and boot messages. Timestamps, hex view, find, save log, send history (↑/↓), DTR/RTS control. **Auto-reconnect** survives resets and replugging. While you upload, the monitor pauses and resumes by itself, so you get no "port busy" errors. |
| **Plotter** | Print `23.5`, `23.5,40` or `temp:23.5,hum:40` one reading per line and it graphs live. |
| **Board info & space** | ESP32: chip, revision, PSRAM, MAC, flash chip, partition table, how full each partition is, which firmware boots (★), firmware name/version/build date, the files in LittleFS/SPIFFS and the saved NVS settings (Preferences, saved WiFi). STM32 (ST-Link): chip, flash size and how much the program uses. Arduino: MCU signature and sketch size. |
| **Flash & upload** | ESP32: **Last Arduino build** finds what you last compiled in Arduino IDE. You can also load a PlatformIO/ESP-IDF project or pick `.bin`s by hand. Addresses are worked out for you, and the data folder can be uploaded as LittleFS/SPIFFS. STM32: `.bin/.hex/.elf` over ST-Link, UART bootloader, USB DFU or CubeProgrammer. Arduino AVR: `.hex` via avrdude. |
| **Backup & extract** | ESP32: read the whole flash and unpack it into firmware `.bin`s, files from the filesystem, NVS settings as JSON, every partition raw, and `partitions.csv`. You can also unpack a dump you already have, or clone a dump onto another board. STM32: dump to `.bin` + `.hex`. Arduino: flash/EEPROM to `.hex`. |
| **Tools** | Shows which helper tools were found and lets you set paths. |

> Extracted firmware is compiled machine code. You can re-flash it or clone it to
> other boards, but it can't be turned back into `.ino`/`.cpp` source.

## STM32 wiring cheat sheet

* **ST-Link (recommended):** SWDIO, SWCLK, GND (+3V3). Nothing else to install. Leave target on
  `auto`: F2/F4/F7/G0/G4/L4/WB are programmed directly, and F0/F1/F3 use pyOCD's built-in
  algorithms. If the chip doesn't answer, tick *Connect under reset* and wire NRST too.
* **UART bootloader:** USB-serial TX→PA10, RX→PA9, BOOT0=1, press reset, upload, BOOT0=0.
* **USB DFU (Black Pill):** hold BOOT0, tap NRST, release. Needs `dfu-util` and the WinUSB
  driver (Zadig).
* **STM32CubeProgrammer:** used automatically if installed (covers every ST chip).

## Files

* `boarddesk/app.py`: the window
* `boarddesk/espparse.py`: partition table, firmware image, OTA, NVS, LittleFS, SPIFFS parsers
* `boarddesk/esp_board.py`: live ESP32 access through esptool
* `boarddesk/stm32_board.py`: ST-Link (pyOCD + direct flash driver), UART, DFU, CubeProgrammer
* `boarddesk/avr_board.py`: avrdude wrapper
* Portable: the .exe saves settings to `BoardDesk.json` next to itself (falls back to
  `%APPDATA%\BoardDesk\config.json` if that folder is read-only, or when run from source).
  Put avrdude, dfu-util or STM32CubeProgrammer in a `tools` folder beside the .exe and they
  are found automatically, whatever drive letter the flash drive gets.
