@echo off
cd /d "%~dp0"
echo Closing any running BuildSheetGenerator ...
taskkill /f /im BuildSheetGenerator.exe >nul 2>&1
timeout /t 2 /nobreak >nul
if exist dist\BuildSheetGenerator.exe del /f /q dist\BuildSheetGenerator.exe
if exist dist\BuildSheetGenerator.exe (echo Could not remove the old exe. Close Build Sheet Generator and try again. & pause & exit /b 1)
echo Building BuildSheetGenerator.exe ...
python -m pip install --upgrade -r requirements.txt
python -m playwright install chromium
python -m PyInstaller --noconfirm --clean build_sheet.spec
echo.
if exist dist\BuildSheetGenerator.exe (echo Done: dist\BuildSheetGenerator.exe) else (echo Build failed - scroll up for the error.)
pause
