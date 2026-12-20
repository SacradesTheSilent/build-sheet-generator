# PyInstaller spec for Build Sheet Generator
# Build with build.bat (or: python -m PyInstaller --noconfirm --clean build_sheet.spec)
import os

datas = [('templates', 'templates')]
if os.path.isdir('static') and os.listdir('static'):
    datas.append(('static', 'static'))

a = Analysis(
    ['app.py'],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=['reportlab', 'playwright', 'playwright.sync_api'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['debug_store', 'tkinter'],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='BuildSheetGenerator',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,          # UPX-packed exes often get flagged by antivirus on store PCs
    console=False,      # no command window; status goes to Documents\BuildSheets\app.log,
                        # and the page's Close app link stops it
    icon=None,
)
