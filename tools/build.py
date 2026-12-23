"""`make build`: versioned PyInstaller build that never deletes earlier builds.

Each run writes a new folder ``dist/MSILaptopControlCenter-<version>-b<N>/`` where <version> comes
from git tags vX.Y.Z (the versioning package: "1.1.0" on a tagged commit, "1.1.0-dev.N" after it) and
<N> is one more than the highest build number already in dist/ for that version. Earlier build folders
are left untouched. The version is baked into the exe (_build_version.py, removed again after the
build), the exe gets Windows file-version info X.Y.Z.<N>, and BUILD_INFO.txt records what was built.
To release: tag vX.Y.Z on the commit, `make build`, then `make release`.

    uv run python tools/build.py            # what `make build` runs
"""
from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import sys
from pathlib import Path

from versioning import current, write_version_file

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
APP = "MSILaptopControlCenter"
SPEC = ROOT / "packaging" / "msi_laptop_control_center.spec"
# The version baked into the exe, which can't ask git (see src/msi_laptop_control_center/__init__.py)
BUILD_VERSION = ROOT / "src" / "msi_laptop_control_center" / "_build_version.py"


def app_version() -> str:
    """The version from git tags vX.Y.Z (the versioning package)."""
    version = current(ROOT)
    if not re.fullmatch(r"\d+\.\d+\.\d+(-dev\.\d+)?", version):
        sys.exit(f"build: version {version!r} is not X.Y.Z or X.Y.Z-dev.N")
    return version


def file_version(version: str, build: int) -> str:
    """Windows file version (four numbers): X.Y.Z.<build> ("-dev.N" has no place in it)."""
    return ".".join(version.split("-")[0].split(".") + [str(build)])


def next_build_number(version: str) -> int:
    pattern = re.compile(rf"^{APP}-{re.escape(version)}-b(\d+)$")
    numbers = [int(m.group(1)) for p in DIST.glob(f"{APP}-{version}-b*") if (m := pattern.match(p.name))]
    return max(numbers, default=0) + 1


def git_commit() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                             timeout=10)
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT,
                               capture_output=True, text=True, timeout=10)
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
    env = dict(os.environ, MSILCC_BUILD_NAME=name, MSILCC_FILE_VERSION=file_version(version, build))
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", str(DIST),
           "--workpath", str(ROOT / "build"), str(SPEC)]
    write_version_file(BUILD_VERSION, version)
    try:
        code = subprocess.call(cmd, cwd=ROOT, env=env)
    finally:
        BUILD_VERSION.unlink(missing_ok=True)   # `make run` asks git again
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
