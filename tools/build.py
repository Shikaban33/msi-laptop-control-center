"""`make build`: versioned PyInstaller build that never deletes earlier builds.

Each run writes a new folder ``dist/MSILaptopControlCenter-<version>-b<N>/`` where <version> is
``msi_laptop_control_center.__version__`` (must match pyproject.toml) and <N> is one more than the
highest build number already in dist/ for that version. Earlier build folders are left untouched.
The exe gets Windows file-version info <version>.<N>, and BUILD_INFO.txt records what was built.

    uv run python tools/build.py            # what `make build` runs
"""
from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
APP = "MSILaptopControlCenter"
SPEC = ROOT / "packaging" / "msi_laptop_control_center.spec"


def app_version() -> str:
    text = (ROOT / "src" / "msi_laptop_control_center" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not m:
        sys.exit("build: __version__ not found in src/msi_laptop_control_center/__init__.py")
    version = m.group(1)
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    if project != version:
        sys.exit(f"build: version mismatch: __init__.py has {version}, pyproject.toml has {project}")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        sys.exit(f"build: version {version!r} must look like MAJOR.MINOR.PATCH")
    return version


def next_build_number(version: str) -> int:
    pattern = re.compile(rf"^{APP}-{re.escape(version)}-b(\d+)$")
    numbers = [int(m.group(1)) for p in DIST.glob(f"{APP}-{version}-b*") if (m := pattern.match(p.name))]
    return max(numbers, default=0) + 1


def git_commit() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                             timeout=10)
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True,
                               timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if out.returncode != 0:
        return "unknown"
    return out.stdout.strip() + (" (uncommitted changes)" if dirty.stdout.strip() else "")


def main() -> int:
    version = app_version()
    build = next_build_number(version)
    name = f"{APP}-{version}-b{build}"
    target = DIST / name
    if target.exists():   # cannot happen (number is new), but never overwrite a build
        sys.exit(f"build: {target} already exists")
    print(f"build: {name}")
    env = dict(os.environ, MSILCC_BUILD_NAME=name, MSILCC_FILE_VERSION=f"{version}.{build}")
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", str(DIST),
           "--workpath", str(ROOT / "build"), str(SPEC)]
    code = subprocess.call(cmd, cwd=ROOT, env=env)
    if code != 0:
        return code
    exe = target / f"{APP}.exe"
    if not exe.is_file():
        sys.exit(f"build: expected {exe} after PyInstaller")
    (target / "BUILD_INFO.txt").write_text(
        f"{APP} {version} build {build}\n"
        f"built:  {dt.datetime.now().isoformat(timespec='seconds')}\n"
        f"commit: {git_commit()}\n"
        f"python: {sys.version.split()[0]}\n",
        encoding="utf-8")
    subprocess.call([sys.executable, str(ROOT / "tools" / "dist_size.py"), str(target)], cwd=ROOT)
    earlier = sorted(p.name for p in DIST.iterdir() if p.is_dir() and p.name != name)
    print(f"build: done -> {exe}")
    if earlier:
        print(f"build: earlier builds kept: {', '.join(earlier)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
