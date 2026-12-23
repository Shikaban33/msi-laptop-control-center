"""`make release`: publish the GitHub release of the tagged build (the versioning package).

Steps: tag the commit ``vX.Y.Z``, ``make build``, then ``make release``. This takes the newest build of
that version in dist/ (``MSILaptopControlCenter-X.Y.Z-b<N>/``), checks it was built from this commit
with no uncommitted changes (its BUILD_INFO.txt), zips it and hands it to ``versioning publish``. That
checks the tag again, pushes it, creates the release (notes: the changes since the previous ``v`` tag)
and uploads the zip as ``MSILaptopControlCenter.zip`` plus ``SHA256SUMS.txt``. The fixed name gives a
link that is always the newest release:
https://github.com/Shikaban33/msi-laptop-control-center/releases/latest/download/MSILaptopControlCenter.zip
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

from versioning import Asset, Release, ReleaseError, current, is_release

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
APP = "MSILaptopControlCenter"


def newest_build(version: str) -> Path | None:
    pattern = re.compile(rf"^{APP}-{re.escape(version)}-b(\d+)$")
    builds = [(int(m.group(1)), p) for p in DIST.glob(f"{APP}-{version}-b*")
              if p.is_dir() and (m := pattern.match(p.name))]
    return max(builds)[1] if builds else None


def head_commit() -> str:
    out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                         timeout=10)
    return out.stdout.strip()


def main() -> int:
    version = current(ROOT)
    if not is_release(version):
        print(f"release: this commit is version {version}, not a release: tag it first "
              "(git tag vX.Y.Z), then make build", file=sys.stderr)
        return 1
    build = newest_build(version)
    if build is None:
        print(f"release: no build of {version} in dist/: run make build first", file=sys.stderr)
        return 1
    info = (build / "BUILD_INFO.txt").read_text(encoding="utf-8") if (build / "BUILD_INFO.txt").is_file() else ""
    m = re.search(r"^commit: (.+)$", info, re.MULTILINE)
    built_from = m.group(1).strip() if m else "unknown"
    if built_from != head_commit():
        print(f"release: {build.name} was built from commit {built_from}, not {head_commit()} "
              "(or with uncommitted changes): run make build again", file=sys.stderr)
        return 1
    archive = Path(shutil.make_archive(str(DIST / f"{APP}-{version}"), "zip", root_dir=DIST, base_dir=build.name))
    print(f"release: {build.name} -> {archive.name}")
    try:
        Release(root=ROOT, prefix="v", assets=[Asset(archive, f"{APP}.zip")],
                title="MSI Laptop Control Center {version}", checksums=True).publish(
            log=lambda line: print(line, flush=True))
    except ReleaseError as e:
        print(f"release: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
