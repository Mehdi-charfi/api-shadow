"""Assemble the npm packages, ready for ``npm pack`` / ``npm publish``.

    python scripts/npm_stage.py platform linux-x64 build/binary/api-shadow dist-npm
    python scripts/npm_stage.py main dist-npm

* ``platform``: ``@api-shadow/cli-<os>-<arch>``, holding the program built by
  scripts/build_binary.py, limited to that OS and CPU with npm's ``os`` / ``cpu`` fields.
  The platform packages live under the ``@api-shadow`` scope (like ``@esbuild/linux-x64``):
  only the project can publish there, and npm packs them as ``api-shadow-cli-<key>-<v>.tgz``.
* ``main``: ``api-shadow-cli`` (npm/api-shadow-cli), the launcher; every platform package
  is an optional dependency, so npm installs only the one that matches the machine.

The version always comes from pyproject.toml, so npm and PyPI never drift apart.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

ROOT = Path(__file__).resolve().parent.parent
MAIN = ROOT / "npm" / "api-shadow-cli"
NAME = "api-shadow-cli"
SCOPE = "@api-shadow"


def platform_name(key: str) -> str:
    """The npm name of the platform package for ``key``, e.g. ``@api-shadow/cli-linux-x64``."""
    return f"{SCOPE}/cli-{key}"

# npm platform key -> (os, cpu, libc or None)
PLATFORMS = {
    "linux-x64": ("linux", "x64", "glibc"),
    "linux-arm64": ("linux", "arm64", "glibc"),
    "linux-x64-musl": ("linux", "x64", "musl"),
    "linux-arm64-musl": ("linux", "arm64", "musl"),
    "darwin-x64": ("darwin", "x64", None),
    "darwin-arm64": ("darwin", "arm64", None),
    "win32-x64": ("win32", "x64", None),
}


def version() -> str:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def base_manifest() -> dict:
    return json.loads((MAIN / "package.json").read_text(encoding="utf-8"))


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def stage_platform(key: str, binary_dir: Path, out: Path) -> Path:
    if key not in PLATFORMS:
        sys.exit(f"unknown platform {key!r} (known: {', '.join(PLATFORMS)})")
    exe = binary_dir / ("api-shadow.exe" if key.startswith("win32") else "api-shadow")
    if not exe.is_file():
        sys.exit(f"{exe} not found: run scripts/build_binary.py first")
    os_name, cpu, libc = PLATFORMS[key]
    base = base_manifest()
    name = platform_name(key)
    target = out / f"{NAME}-{key}"
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(binary_dir, target / "bin" / "api-shadow")  # keeps the executable bit
    manifest = {
        "name": name,
        "version": version(),
        "description": f"The prebuilt api-shadow program for {os_name} {cpu}. Install {NAME} instead.",
        "homepage": base["homepage"],
        "repository": base["repository"],
        "license": base["license"],
        "os": [os_name],
        "cpu": [cpu],
        "files": ["bin/"],
        "preferUnplugged": True,
    }
    if libc:
        manifest["libc"] = [libc]
    write_json(target / "package.json", manifest)
    (target / "README.md").write_text(
        f"# {name}\n\nThe prebuilt api-shadow program for {os_name} {cpu}, used by "
        f"[{NAME}](https://www.npmjs.com/package/{NAME}). Install that package instead.\n",
        encoding="utf-8",
    )
    shutil.copy2(ROOT / "LICENSE", target / "LICENSE")
    return target


def stage_main(out: Path) -> Path:
    target = out / NAME
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(MAIN, target)
    manifest = base_manifest()
    manifest["version"] = version()
    manifest["optionalDependencies"] = {platform_name(key): version() for key in PLATFORMS}
    manifest["files"] = sorted(set(manifest["files"]) | {"README.md", "LICENSE"})
    write_json(target / "package.json", manifest)
    shutil.copy2(ROOT / "LICENSE", target / "LICENSE")
    return target


def main(argv: list[str]) -> None:
    if len(argv) == 4 and argv[0] == "platform":
        print(stage_platform(argv[1], Path(argv[2]), Path(argv[3])))
    elif len(argv) == 2 and argv[0] == "main":
        print(stage_main(Path(argv[1])))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
