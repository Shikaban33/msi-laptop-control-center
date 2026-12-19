# MSI Laptop Control Center: uv-driven tasks.
#
# Portable on purpose: every recipe is a single `uv run ...` command (no shell-specific syntax,
# env vars or quoting), so it behaves the same whether GNU make (e.g. the Chocolatey build) runs
# recipes through cmd.exe or sh. Helper logic lives in tools/*.py.
UV ?= uv
PY := $(UV) run python

.DEFAULT_GOAL := help
.PHONY: help sync run run-admin run-mock test lint fmt check build clean profile-startup

help:
	@echo MSI Laptop Control Center - make targets
	@echo make sync: install/refresh dependencies with uv
	@echo make run-mock: run with the simulated backend - safe, start here
	@echo make run: run on the real MSI backend - read-only unless writes are enabled in Settings
	@echo make run-admin: same as run, elevated with a UAC prompt - reading the MSI firmware needs admin
	@echo make test: run the test suite - mock and fakes only
	@echo make lint: ruff lint
	@echo make fmt: ruff autofix: import order and safe fixes
	@echo make check: lint + byte-compile + tests
	@echo make build: PyInstaller onedir build into dist/MSILaptopControlCenter
	@echo make clean: remove build output and caches
	@echo make profile-startup: measure cold start with -X importtime - mock, offscreen

sync:
	$(UV) sync

run-mock:
	$(PY) -m msi_laptop_control_center --mock

run:
	$(PY) -m msi_laptop_control_center

run-admin:
	$(PY) tools/elevate.py

test:
	$(UV) run pytest -q

lint:
	$(UV) run ruff check src tests tools packaging

fmt:
	$(UV) run ruff check --fix src tests tools packaging

check: lint
	$(PY) -m compileall -q src tools
	$(UV) run pytest -q

build:
	$(UV) run pyinstaller --noconfirm --clean --distpath dist --workpath build packaging/msi_laptop_control_center.spec
	$(PY) tools/dist_size.py dist/MSILaptopControlCenter

clean:
	$(PY) tools/clean.py

profile-startup:
	$(PY) tools/profile_startup.py 5
