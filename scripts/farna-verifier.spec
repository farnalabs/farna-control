# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the standalone evidence verifier (FAR-3262).

The ONE canonical source is ``scripts/verify_evidence_pack.py``. This spec only
packages that file as a one-file executable named ``farna-verifier`` (PyInstaller
appends ``.exe`` on Windows). It never bundles the ``farna`` package or any
repository file the verifier would need at runtime: the executable is meant to be
copied alone to an empty directory and run there.
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules

SCRIPT = Path(SPECPATH).resolve() / "verify_evidence_pack.py"

# ``cryptography`` loads its Rust binding and primitives dynamically. Collect
# the submodules and the native libraries explicitly so a frozen build can load
# the Ed25519 backend without the build environment present at runtime.
cryptography_submodules = collect_submodules("cryptography")
cryptography_binaries = collect_dynamic_libs("cryptography")

a = Analysis(
    [str(SCRIPT)],
    pathex=[str(SCRIPT.parent)],
    binaries=cryptography_binaries,
    datas=[],
    hiddenimports=cryptography_submodules,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["farna", "tkinter"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="farna-verifier",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
