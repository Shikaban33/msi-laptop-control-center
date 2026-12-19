"""`make clean`: remove build output and caches (portable replacement for rm -rf)."""
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = ["build", "dist", ".pytest_cache", ".ruff_cache"]

for name in TARGETS:
    shutil.rmtree(ROOT / name, ignore_errors=True)
for d in [*ROOT.joinpath("src").rglob("__pycache__"), *ROOT.joinpath("tests").rglob("__pycache__"),
          *ROOT.joinpath("tools").rglob("__pycache__")]:
    shutil.rmtree(d, ignore_errors=True)
print("cleaned:", ", ".join(TARGETS), "+ __pycache__")
sys.exit(0)
