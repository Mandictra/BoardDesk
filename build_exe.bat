@echo off
rem Builds dist\BoardDesk.exe - a standalone app that needs no Python install.
cd /d "%~dp0"
python -m pip install -q pyinstaller -r requirements.txt || goto :fail
python -m PyInstaller --noconfirm --clean --onefile --windowed --name BoardDesk ^
  --icon boarddesk\assets\boarddesk.ico --add-data "boarddesk\assets;boarddesk\assets" ^
  --collect-all esptool --collect-all pyocd --collect-all cmsis_pack_manager ^
  --collect-all pylink --collect-all libusb_package --collect-all capstone ^
  --collect-all littlefs --collect-all stm32loader --collect-submodules serial ^
  BoardDesk.pyw || goto :fail
echo.
echo Done: dist\BoardDesk.exe
pause
exit /b 0
:fail
echo Build failed.
pause
exit /b 1
