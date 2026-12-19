"""`make clean`: remove temporary build files and caches (portable replacement for rm -rf).

Finished builds in dist/ are kept; `make clean-builds` (``--builds``) deletes them too."""
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = ["build", ".pytest_cache", ".ruff_cache"] + (["dist"] if "--builds" in sys.argv[1:] else [])

for name in TARGETS:
    shutil.rmtree(ROOT / name, ignore_errors=True)
for d in [*ROOT.joinpath("src").rglob("__pycache__"), *ROOT.joinpath("tests").rglob("__pycache__"),
          *ROOT.joinpath("tools").rglob("__pycache__")]:
    shutil.rmtree(d, ignore_errors=True)
print("cleaned:", ", ".join(TARGETS), "+ __pycache__")
sys.exit(0)
