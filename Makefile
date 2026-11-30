# ---------------------------------------------------------------------------
# YanMen Unified Model Gateway - developer/operations entry points.
# Run `make` (or `make help`) for the target list.
# ---------------------------------------------------------------------------

.DEFAULT_GOAL := help
SHELL := /bin/bash

# The project root.  Required to be $(CURDIR) so `make -C <dir>` works too.
APP_DIR := $(CURDIR)

VENV := $(APP_DIR)/.venv
PYTHON := $(VENV)/bin/python
PIP := $(VENV)/bin/pip

# Prefer an explicit Python 3.12; fall back to the bundled runtime used by
# this workspace, then to whatever python3 is on PATH.
PYTHON_BIN ?= $(shell if command -v python3.12 >/dev/null 2>&1; then command -v python3.12; \
	elif [ -x "$(APP_DIR)/../.runtimes/python/bin/python3.12" ]; then \
		echo "$(APP_DIR)/../.runtimes/python/bin/python3.12"; \
	else command -v python3; fi)

# Version comes from pyproject.toml, with a safe fallback for dry runs.
VERSION := $(shell sed -n 's/^version = "\(.*\)"/\1/p' "$(APP_DIR)/pyproject.toml" 2>/dev/null | head -n 1)
ifeq ($(strip $(VERSION)),)
VERSION := 0.0.0
endif

IMAGE ?= mgateway:$(VERSION)
DIST_DIR := $(APP_DIR)/dist
ARCHIVE := mgateway-$(VERSION).tar.gz

# Explicit release whitelist (never package the venv, data, logs or secrets).
DIST_PATHS := gateway static laya deploy docs main.py pyproject.toml requirements.txt README.md CHANGELOG.md

.PHONY: help venv install test run lint dist release docker-build clean

help:
	@echo "YanMen Unified Model Gateway"
	@echo "  root: $(APP_DIR)"
	@echo ""
	@printf "  %-14s %s\n" "help" "Show this help (default target)"
	@printf "  %-14s %s\n" "venv" "Create .venv with Python 3.12 (no-op if present)"
	@printf "  %-14s %s\n" "install" "Install runtime dependencies into .venv"
	@printf "  %-14s %s\n" "test" "Run the pytest suite"
	@printf "  %-14s %s\n" "run" "Start the gateway locally (python main.py)"
	@printf "  %-14s %s\n" "lint" "Byte-compile gateway/ and laya/ (syntax check)"
	@printf "  %-14s %s\n" "dist" "Build dist/$(ARCHIVE) + SHA256SUMS from the whitelist"
	@printf "  %-14s %s\n" "docker-build" "Build the container image ($(IMAGE))"
	@printf "  %-14s %s\n" "clean" "Remove build/cache artifacts (keeps .venv/data/logs)"
	@echo ""
	@echo "Note: the Docker image requires UI_USERNAME and UI_PASSWORD at runtime."

venv:
	@if [ -x "$(PYTHON)" ]; then \
		echo "venv already present: $(VENV)"; \
	else \
		echo "creating venv with $(PYTHON_BIN)"; \
		"$(PYTHON_BIN)" -c 'import sys; assert sys.version_info[:2] == (3, 12), "Python 3.12 required, got %s" % sys.version' && \
		"$(PYTHON_BIN)" -m venv "$(VENV)"; \
	fi

install: venv
	cd "$(APP_DIR)" && "$(PIP)" install -r requirements.txt

test: venv
	cd "$(APP_DIR)" && "$(PYTHON)" -m pytest tests -q
	# 分开跑：两个目录都有 conftest.py，同一 session 会互相遮蔽
	cd "$(APP_DIR)" && "$(PYTHON)" -m pytest laya/tests -q

run: venv
	cd "$(APP_DIR)" && "$(PYTHON)" main.py

# `laya/` is an optional sidecar component in some distributions; skip it
# cleanly when it is not present so `make lint` also works on this checkout.
lint: venv
	cd "$(APP_DIR)" && "$(PYTHON)" -m compileall -q gateway
	@if [ -d "$(APP_DIR)/laya" ]; then \
		cd "$(APP_DIR)" && "$(PYTHON)" -m compileall -q laya; \
	else \
		echo "laya/ not present - skipping its compileall check"; \
	fi

release:
	@GITHUB_TOKEN="$${GITHUB_TOKEN:-}" "$(APP_DIR)/scripts/release.sh" $(filter-out $@,$(MAKECMDGOALS))

dist:
	@mkdir -p "$(DIST_DIR)"
	@cd "$(APP_DIR)" && { \
		paths=""; \
		for p in $(DIST_PATHS); do \
			if [ -e "$$p" ]; then paths="$$paths $$p"; else echo "skip missing $$p"; fi; \
		done; \
		tar -czf "$(DIST_DIR)/$(ARCHIVE)" \
			--exclude='*__pycache__*' \
			--exclude='*.py[co]' \
			--exclude='*.db' \
			--exclude='*.db-*' \
			--exclude='*.log' \
			--exclude='.pytest_cache' \
			--exclude='*/__pycache__' \
			--exclude='.DS_Store' \
			--exclude='*.zip' \
			--exclude='*.tar.gz' \
			--exclude='.env' \
			--exclude='.env.*' \
			--exclude='deploy/env.sh' \
			--exclude='deploy/CREDENTIALS.md' \
			$$paths; \
	}
	@cd "$(DIST_DIR)" && if command -v shasum >/dev/null 2>&1; then \
		shasum -a 256 "$(ARCHIVE)" > SHA256SUMS; \
	else \
		sha256sum "$(ARCHIVE)" > SHA256SUMS; \
	fi
	@echo "built $(DIST_DIR)/$(ARCHIVE)"
	@cat "$(DIST_DIR)/SHA256SUMS"

docker-build:
	cd "$(APP_DIR)" && docker build -t "$(IMAGE)" .

clean:
	rm -rf "$(APP_DIR)/build" "$(APP_DIR)/dist" "$(APP_DIR)/.pytest_cache"
	rm -rf "$(APP_DIR)/.mypy_cache" "$(APP_DIR)/.ruff_cache"
	@rm -rf "$(APP_DIR)"/*.egg-info
	@for d in gateway tests laya; do \
		if [ -d "$(APP_DIR)/$$d" ]; then \
			find "$(APP_DIR)/$$d" -type d -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true; \
			find "$(APP_DIR)/$$d" -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete 2>/dev/null || true; \
		fi; \
	done
	@echo "cleaned build/test artifacts (kept .venv, data/, logs/)"
