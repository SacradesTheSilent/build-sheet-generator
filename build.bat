@echo off
cd /d "%~dp0"
echo Building BuildSheetGenerator.exe ...
python -m pip install --upgrade -r requirements.txt
python -m playwright install chromium
python -m PyInstaller --noconfirm --clean build_sheet.spec
echo.
if exist dist\BuildSheetGenerator.exe (echo Done: dist\BuildSheetGenerator.exe) else (echo Build failed - scroll up for the error.)
pause
