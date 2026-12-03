#!/bin/sh
# Fail closed: each gate must succeed in the locked project environment.
set -eu
unset PYTEST_ADDOPTS PYTEST_PLUGINS PYTHONPATH PYTHONSTARTUP PYTEST_CURRENT_TEST || true

uv lock --check
uv sync --locked
uv run --locked ruff check --no-fix .
uv run --locked ruff format --check .
uv run --locked python scripts/check_verification_integrity.py
uv run --locked mypy --no-incremental
uv run --locked --all-extras mypy --no-incremental
uv sync --locked

TMP_GATE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/clintrai-pytest-gate.XXXXXX")"
trap 'rm -rf "$TMP_GATE_DIR"' EXIT

PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 uv run --locked python -m pytest \
  -p pytest_asyncio.plugin \
  -p pytest_httpx \
  -p hypothesis.extra.pytestplugin \
  -p pytest_cov \
  -p scripts.pytest_selection_plugin \
  --cov=clintrai --cov-branch --cov-report=term-missing \
  --junitxml="$TMP_GATE_DIR/det.xml" \
  --selection-receipt="$TMP_GATE_DIR/det-receipt.json"

PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 uv run --locked python -m pytest \
  -p pytest_asyncio.plugin \
  -p pytest_httpx \
  -p hypothesis.extra.pytestplugin \
  -p pytest_randomly \
  -p scripts.pytest_selection_plugin \
  --randomly-seed=20261202 \
  --junitxml="$TMP_GATE_DIR/rand.xml" \
  --selection-receipt="$TMP_GATE_DIR/rand-receipt.json"

uv run --locked python scripts/check_pytest_gate.py \
  --deterministic "$TMP_GATE_DIR/det.xml" \
  --randomized "$TMP_GATE_DIR/rand.xml" \
  --det-receipt "$TMP_GATE_DIR/det-receipt.json" \
  --rand-receipt "$TMP_GATE_DIR/rand-receipt.json"

uv build
uv run --locked python scripts/verify_wheel.py

uv run --isolated --locked --no-dev --extra nlp python scripts/verify_optional_profiles.py --profile nlp --isolated-check
uv run --isolated --locked --no-dev --extra ml python scripts/verify_optional_profiles.py --profile ml --isolated-check
uv run --isolated --locked --no-dev --extra orchestration python scripts/verify_optional_profiles.py --profile all

uv sync --locked
