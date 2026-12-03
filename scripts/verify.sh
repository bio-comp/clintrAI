#!/bin/sh
# Fail closed: each gate must succeed in the locked project environment.
set -eu
unset PYTEST_ADDOPTS || true
uv lock --check
uv sync --locked
uv run --locked ruff check --no-fix .
uv run --locked ruff format --check .
uv run --locked python scripts/check_verification_integrity.py
uv run --locked mypy --no-incremental
uv run --locked --all-extras mypy --no-incremental
uv sync --locked

TMP_JUNIT_DIR="$(mktemp -d "${TMPDIR:-/tmp}/clintrai-junit.XXXXXX")"
trap 'rm -rf "$TMP_JUNIT_DIR"' EXIT

uv run --locked pytest -p no:randomly --cov=clintrai --cov-branch --cov-report=term-missing --junitxml="$TMP_JUNIT_DIR/det.xml"
uv run --locked pytest --randomly-seed=20261202 --junitxml="$TMP_JUNIT_DIR/rand.xml"
uv run --locked python scripts/check_pytest_gate.py --deterministic "$TMP_JUNIT_DIR/det.xml" --randomized "$TMP_JUNIT_DIR/rand.xml"
uv build
uv run --locked python scripts/verify_wheel.py
