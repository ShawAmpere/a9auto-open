# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir specification for a9auto-open.

Externalized runtime assets (`data/` and `models/`) are intentionally NOT
bundled inside the binary; `build/build_exe.ps1` copies them alongside
`dist/a9auto/a9auto.exe` so users can customize tracks, rules, configs, and
RapidOCR ONNX models without rebuilding.
"""

from pathlib import Path
from PyInstaller.utils.hooks import collect_all

SPEC_DIR = Path(SPECPATH).resolve()
REPO_ROOT = SPEC_DIR.parent
SRC_DIR = REPO_ROOT / "src"
STATIC_DIR = SRC_DIR / "a9auto" / "web" / "static"

datas = []
binaries = []
if STATIC_DIR.is_dir():
    datas.append((str(STATIC_DIR), "a9auto/web/static"))

hiddenimports = [
    # Core a9auto packages (loaded lazily by CLI subcommands)
    "a9auto.config",
    "a9auto.domain",
    "a9auto.domain.models",
    "a9auto.domain.rules",
    "a9auto.domain.repository",
    "a9auto.engine",
    "a9auto.engine.scheduler",
    "a9auto.engine.race_runner",
    "a9auto.engine.stats",
    "a9auto.engine.page_fsm",
    "a9auto.engine.tasks",
    "a9auto.engine.actions",
    "a9auto.engine.flows",
    "a9auto.engine.flows.enter_page",
    "a9auto.engine.flows.common_flows",
    "a9auto.engine.flows.select_car",
    "a9auto.engine.runtime",
    "a9auto.capture",
    "a9auto.capture.dpi",
    "a9auto.capture.window",
    "a9auto.capture.wgc",
    "a9auto.vision",
    "a9auto.vision.ocr",
    "a9auto.vision.template",
    "a9auto.vision.inspector",
    "a9auto.input",
    "a9auto.input.base",
    "a9auto.input.vigem",
    "a9auto.input.guard",
    "a9auto.input.hotkey",
    "a9auto.input.spend_guard",
    "a9auto.web",
    "a9auto.web.server",
    # Uvicorn dynamic imports
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    # pywin32 Win32 API bindings
    "win32gui",
    "win32con",
    "win32api",
    "win32process",
    "pywintypes",
    "pyclipper",
    "shapely",
]

# Bundle Windows native runtime dependencies cleanly via PyInstaller hooks:
# - vgamepad (includes ViGEmClient.dll)
# - windows_capture (includes windows_capture.pyd)
# - onnxruntime (includes onnxruntime.dll / providers_shared / pybind11_state.pyd)
# - rapidocr_onnxruntime (config.yaml + submodules; exclude duplicated .onnx weights
#   because models/ is externalized alongside dist/a9auto/a9auto.exe)
for _pkg, _skip_onnx in (
    ("vgamepad", False),
    ("windows_capture", False),
    ("onnxruntime", True),
    ("rapidocr_onnxruntime", True),
):
    _d, _b, _h = collect_all(_pkg)
    if _skip_onnx:
        _d = [(src, dst) for src, dst in _d if not src.lower().endswith(".onnx")]
    datas += _d
    binaries += _b
    hiddenimports += _h

excludes = [
    "tkinter",
    "_tkinter",
    "matplotlib",
    "scipy",
    "torch",
    "pandas",
    "PyQt5",
    "PySide6",
    "IPython",
    "jupyter",
    "notebook",
    "pytest",
]

a = Analysis(
    [str(SRC_DIR / "a9auto" / "__main__.py")],
    pathex=[str(SRC_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="a9auto",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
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
    upx=False,
    upx_exclude=[],
    name="a9auto",
)
