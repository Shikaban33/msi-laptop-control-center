"""Print the size of a PyInstaller dist folder (used by `make build`)."""
import sys
from pathlib import Path

root = Path(sys.argv[1] if len(sys.argv) > 1 else "dist/MSILaptopControlCenter")
if not root.is_dir():
    sys.exit(f"{root} not found")
files = [p for p in root.rglob("*") if p.is_file()]
total = sum(p.stat().st_size for p in files)
print(f"{root}: {total / 1024 / 1024:.1f} MiB in {len(files)} files")
biggest = sorted(files, key=lambda p: p.stat().st_size, reverse=True)[:8]
for p in biggest:
    print(f"  {p.stat().st_size / 1024 / 1024:6.1f} MiB  {p.relative_to(root)}")
