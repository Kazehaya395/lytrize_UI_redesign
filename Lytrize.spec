# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules

_SPEC_ROOT = Path(SPECPATH).resolve()
_ENTRY = _SPEC_ROOT / 'build' / '_lytrize_entry.py'
if not _ENTRY.exists():
    _ENTRY = _SPEC_ROOT / 'desktop' / 'app.py'

datas = [(str(_SPEC_ROOT / 'backend' / 'assets'), 'backend/assets')]
if (_SPEC_ROOT / 'plugins').is_dir():
    datas.append((str(_SPEC_ROOT / 'plugins'), 'plugins'))
if (_SPEC_ROOT / 'LICENSE').is_file():
    datas.append((str(_SPEC_ROOT / 'LICENSE'), '.'))

binaries = []
hiddenimports = (
    collect_submodules('openpyxl')
    + collect_submodules('fastexcel')
    + collect_submodules('duckdb')
    + collect_submodules('msal')
)
for _pkg in ('PySide6', 'polars', 'pyarrow', 'fastexcel', 'duckdb', 'msal', 'cryptography'):
    tmp_ret = collect_all(_pkg)
    datas += tmp_ret[0]
    binaries += tmp_ret[1]
    hiddenimports += tmp_ret[2]

try:
    tmp_ret = collect_all('polars_runtime_compat')
    datas += tmp_ret[0]
    binaries += tmp_ret[1]
    hiddenimports += tmp_ret[2]
except Exception:
    pass

_ICON = _SPEC_ROOT / 'backend' / 'assets' / 'lytrize.ico'

a = Analysis(
    [str(_ENTRY)],
    pathex=[str(_SPEC_ROOT), str(_SPEC_ROOT / 'backend')],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'pytest', '_pytest'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='Lytrize',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(_ICON) if _ICON.is_file() else None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='Lytrize',
)
