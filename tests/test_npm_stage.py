"""scripts/npm_stage.py: the npm platform packages, including Alpine (musl)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("npm_stage", ROOT / "scripts" / "npm_stage.py")
npm_stage = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(npm_stage)


def _fake_binary(tmp_path: Path) -> Path:
    binary_dir = tmp_path / "binary"
    binary_dir.mkdir(parents=True)
    exe = binary_dir / "api-shadow"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    return binary_dir


def _manifest(target: Path) -> dict:
    return json.loads((target / "package.json").read_text(encoding="utf-8"))


def test_musl_platforms_declare_musl_libc(tmp_path):
    for key, cpu in (("linux-x64-musl", "x64"), ("linux-arm64-musl", "arm64")):
        target = npm_stage.stage_platform(key, _fake_binary(tmp_path / key), tmp_path / "dist")
        manifest = _manifest(target)
        assert manifest["name"] == f"@api-shadow/cli-{key}"
        assert manifest["os"] == ["linux"]
        assert manifest["cpu"] == [cpu]
        assert manifest["libc"] == ["musl"]


def test_glibc_platforms_still_declare_glibc(tmp_path):
    target = npm_stage.stage_platform("linux-x64", _fake_binary(tmp_path), tmp_path / "dist")
    assert _manifest(target)["libc"] == ["glibc"]


def test_main_package_depends_on_every_platform(tmp_path):
    manifest = _manifest(npm_stage.stage_main(tmp_path / "dist"))
    assert set(manifest["optionalDependencies"]) == {
        f"@api-shadow/cli-{key}" for key in npm_stage.PLATFORMS
    }
    assert "@api-shadow/cli-linux-x64-musl" in manifest["optionalDependencies"]
    assert "@api-shadow/cli-linux-arm64-musl" in manifest["optionalDependencies"]


def test_launcher_maps_musl_to_musl_packages():
    launcher = (ROOT / "npm" / "api-shadow-cli" / "bin" / "api-shadow.js").read_text(
        encoding="utf-8"
    )
    assert '"linux-x64-musl": "@api-shadow/cli-linux-x64-musl"' in launcher
    assert '"linux-arm64-musl": "@api-shadow/cli-linux-arm64-musl"' in launcher
