#!/usr/bin/env python3
"""Register and package the IAE runtime shipped with this NDT Agent checkout."""

import argparse
import hashlib
import json
import os
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = Path("configs/ndt-software/iae/plugin.json")
PROGRAM = Path("backend/native/ndt_sdk_plugin.py")
SDK = Path("instrument-sdks/iae")
DEPLOYMENT = Path("instrument-sdks/plugins/iae")
PLATFORM_FILES = {
    "windows-data": ("AnaData.h", "IAEAnaExport.h", "IAE_Ana.dll", "IAE_AnaDemo.exe", "ndt-iae.exe"),
    "linux": ("AnaData.h", "IAEAnaExport.h", "libIAE_Ana.so.1", "IAE_AnaDemo", "ndt-iae"),
}
PROJECT_FILES = (
    MANIFEST,
    PROGRAM,
    SDK / "IAE.lic.example",
    Path("configs/ndt.experts.yaml"),
    Path("skills/public/ndt-iae-impact-echo/SKILL.md"),
    Path("backend/app/ndt/iae_runtime.py"),
    Path("backend/app/ndt/iae_results.py"),
    Path("backend/app/ndt/iae_settings.py"),
    Path("backend/app/ndt/experts.py"),
    Path("backend/app/ndt/tools/__init__.py"),
    Path("backend/native/iae/README.md"),
    Path("backend/native/iae/runner.cpp"),
    Path("backend/native/iae/IAE_Ana.def"),
    Path("backend/native/iae/build.cmd"),
    Path("backend/native/iae/build.sh"),
    Path("backend/Dockerfile"),
    Path("docker/docker-compose.local.yaml"),
    Path("docker/docker-compose.server.yaml"),
    Path("scripts/package_iae_sdk.py"),
)
EXECUTABLE_FILES = {SDK / "linux" / "ndt-iae", SDK / "linux" / "IAE_AnaDemo", Path("backend/native/iae/build.sh")}


def digest(contents: bytes) -> str:
    return hashlib.sha256(contents).hexdigest()


def write_binding(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() == content:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp_path = Path(handle.name)
        handle.write(content)
    try:
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def package(destination: Path) -> Path:
    history = (ROOT / MANIFEST.parent / "history").glob("*.json")
    paths = [*PROJECT_FILES, *(path.relative_to(ROOT) for path in history)]
    paths.extend(SDK / platform / name for platform, files in PLATFORM_FILES.items() for name in files)
    files = {path: (ROOT / path).read_bytes() for path in paths}
    manifest = json.loads(files[MANIFEST])
    version = manifest["version"]
    manifest_digest = digest(files[MANIFEST])
    program_digest = digest(files[PROGRAM])
    executor = DEPLOYMENT / f"ndt_sdk_plugin-{program_digest[:16]}.py"
    registration = DEPLOYMENT / f"{manifest_digest}.json"
    files[executor] = files[PROGRAM]
    files[registration] = (json.dumps({"program": executor.name, "sha256": program_digest}, indent=2) + "\n").encode()
    write_binding(ROOT / executor, files[executor])
    write_binding(ROOT / registration, files[registration])

    files[Path("SHA256SUMS")] = "".join(
        f"{digest(contents)}  {path.as_posix()}\n" for path, contents in sorted(files.items())
    ).encode("utf-8")
    destination.mkdir(parents=True, exist_ok=True)
    output = destination / f"iae-sdk-{version}-windows-linux-x64.zip"
    with tempfile.NamedTemporaryFile(dir=destination, delete=False) as handle:
        temp_path = Path(handle.name)
    try:
        with zipfile.ZipFile(temp_path, "w") as archive:
            for path, contents in sorted(files.items()):
                entry = zipfile.ZipInfo(path.as_posix())
                entry.create_system = 3
                entry.external_attr = (0o100755 if path in EXECUTABLE_FILES else 0o100644) << 16
                entry.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(entry, contents)
        os.replace(temp_path, output)
    finally:
        temp_path.unlink(missing_ok=True)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "outputs" / "iae-sdk-package")
    print(package(parser.parse_args().output.resolve()))
