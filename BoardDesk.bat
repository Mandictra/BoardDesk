@echo off
rem Double-click to start BoardDesk. First run installs the Python packages it needs.
cd /d "%~dp0"
python -c "import serial, esptool, littlefs, pyocd, stm32loader, intelhex" 1>nul 2>nul
if errorlevel 1 (
    echo Installing what BoardDesk needs - first run only, takes a minute...
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo Install failed. Is Python installed and on PATH?  https://www.python.org/downloads/
        pause
        exit /b 1
    )
)
start "" pythonw "%~dp0BoardDesk.pyw"
