# -*- mode: python ; coding: utf-8 -*-
import os
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules

_SPEC_ROOT = Path(SPECPATH).resolve()
_ENTRY = _SPEC_ROOT / 'build' / '_lytrize_entry.py'
if not _ENTRY.exists():
    _ENTRY = _SPEC_ROOT / 'desktop' / 'app.py'

datas = [(str(_SPEC_ROOT / 'backend' / 'assets'), 'backend/assets')]
if (_SPEC_ROOT / 'plugins').is_dir():
    datas.append((str(_SPEC_ROOT / 'plugins'), 'plugins'))
binaries = []
hiddenimports = collect_submodules('openpyxl') + collect_submodules('fastexcel') + collect_submodules('duckdb')
tmp_ret = collect_all('PySide6')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('polars')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('pyarrow')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('fastexcel')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('duckdb')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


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
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='Lytrize',
)
