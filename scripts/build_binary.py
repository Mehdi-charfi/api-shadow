"""Freeze api-shadow into a standalone program (no Python needed) with PyInstaller.

    python scripts/build_binary.py            # -> build/binary/api-shadow/

The output is a folder (PyInstaller "onedir"): it starts faster than a single
self-extracting file and is less often flagged by antivirus tools. The npm platform
packages ship this folder as is (see scripts/npm_stage.py).
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "build" / "binary"
WORK = ROOT / "build" / "pyinstaller"

ENTRY = '''\
from api_shadow.cli import main

if __name__ == "__main__":
    main()
'''

# Packages that import parts of themselves by name at run time, which static analysis misses
# (uvicorn's loop/protocol modules, anyio's backends). Anything broader bundles unused code.
COLLECT = ["api_shadow", "uvicorn", "anyio"]
# PIL is installed alongside the mcp SDK (for image content) but never used by api-shadow's
# stdio server; setuptools is not needed at run time either. (cryptography looks
# unused too, but mcp imports it at start-up.)
EXCLUDE = ["PIL", "tkinter", "pytest", "IPython", "setuptools"]
# zstandard ships a C backend and a cffi one; CPython imports the C one, so the cffi one
# (about as large) is dead weight.
EXCLUDE += ["zstandard.backend_cffi", "zstandard._cffi"]


def main() -> None:
    import PyInstaller.__main__

    shutil.rmtree(OUT, ignore_errors=True)
    shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(parents=True)
    entry = WORK / "api_shadow_entry.py"
    entry.write_text(ENTRY, encoding="utf-8")
    args = [
        str(entry),
        "--name", "api-shadow",
        "--onedir",
        "--console",
        "--noupx",  # PyInstaller uses UPX if it finds it; UPX trips antivirus tools
        "--noconfirm",
        "--clean",
        "--distpath", str(OUT),
        "--workpath", str(WORK),
        "--specpath", str(WORK),
        "--paths", str(ROOT / "src"),
        "--copy-metadata", "api-shadow",
    ]
    if sys.platform != "win32":
        # Drop debug symbols from the bundled shared libraries: most of the Linux size.
        args.append("--strip")
    for package in COLLECT:
        args += ["--collect-submodules", package]
    for module in EXCLUDE:
        args += ["--exclude-module", module]
    PyInstaller.__main__.run(args)
    exe = OUT / "api-shadow" / ("api-shadow.exe" if sys.platform == "win32" else "api-shadow")
    if not exe.exists():
        sys.exit(f"build failed: {exe} is missing")
    print(f"built {exe}")


if __name__ == "__main__":
    main()
