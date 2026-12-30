# -*- mode: python ; coding: utf-8 -*-
import os
import shutil
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

# Poppler, for Media > PDF Archival Info (see pdf_report.py). Taken from the
# build machine's PATH; needs the Windows build that keeps its DLLs beside the
# tools. Added to COLLECT as DATA in its own folder, so PyInstaller neither
# compresses it nor mixes its DLLs with the app's own. Poppler is GPL: its
# licence is shipped with it.
_poppler_tools = ('pdfinfo', 'pdffonts', 'pdfimages', 'pdfdetach')
_found = shutil.which('pdfinfo')
if not _found:
    raise SystemExit('Poppler not found: put its bin folder on PATH to build.')
_poppler_bin = Path(_found).resolve().parent
_poppler_files = [_poppler_bin / f'{t}.exe' for t in _poppler_tools]
_poppler_files += sorted(_poppler_bin.glob('*.dll'))
_licences = sorted(_poppler_bin.parents[1].glob('share/poppler/COPYING*'))
if not _licences or not (_poppler_bin / 'poppler.dll').exists():
    raise SystemExit(f'{_poppler_bin} is not a complete Poppler for Windows '
                     '(poppler.dll or the COPYING files are missing).')
# The Microsoft C++ runtime Poppler links to, which a clean PC may not have.
_runtime = [Path(os.environ['SystemRoot'], 'System32', name) for name in
            ('msvcp140.dll', 'vcruntime140.dll', 'vcruntime140_1.dll')]
poppler = [(f'poppler/{f.name}', str(f), 'DATA')
           for f in _poppler_files + _runtime + _licences]

# exiftool.exe is only a launcher: it needs its Perl folder beside it. DATA, so
# PyInstaller leaves Perl's DLLs alone.
_exiftool_files = Path('.venv/Scripts/exiftool_files')
if not list(_exiftool_files.glob('perl5*.dll')):
    raise SystemExit(f'{_exiftool_files} is missing or incomplete.')
exiftool = [(f'exiftool_files/{f.relative_to(_exiftool_files).as_posix()}',
             str(f.resolve()), 'DATA')
            for f in _exiftool_files.rglob('*') if f.is_file()]

datas = [('src/cdash_digester/gui/assets', 'cdash_digester/gui/assets'),
         ('src/cdash_digester/csv_mappings', 'cdash_digester/csv_mappings')]
binaries = [('.venv/Scripts/exiftool.exe', '.')]
hiddenimports = ['fitz']
tmp_ret = collect_all('fitz')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['run_gui.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='cdash-digester',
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
    icon=['src\\cdash_digester\\gui\\assets\\icon.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    poppler,
    exiftool,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='cdash-digester',
)
